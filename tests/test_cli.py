import contextlib
import hashlib
import hmac
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from journeywatch import cli
from tests.helpers import HookServer, TestAPI, make_raw_check, make_step

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def manual_signature(secret: str, timestamp: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + body, hashlib.sha256).hexdigest()


class CliTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = TestAPI().start()
        cls.base = cls.api.base_url

    @classmethod
    def tearDownClass(cls):
        cls.api.stop()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.checks = self.root / "checks"
        self.checks.mkdir()
        self.db = str(self.root / "jw.db")
        self.env_file = self.root / ".env"
        self.env_file.write_text(f"JW_CLI_BASE={self.base}\n", encoding="utf-8")

    def run_cli(self, argv, env=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env or {}, clear=False), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 2
        return code, out.getvalue(), err.getvalue()

    def write_check(self, name="cli-check", steps=None, filename="check.json", **overrides):
        if steps is None:
            steps = [make_step("ping", "${JW_CLI_BASE}/health", expect={
                "status": 200,
                "json_path": [{"path": "$.status", "equals": "ok"}],
            })]
        raw = make_raw_check(steps, name=name, timeout_seconds=2, **overrides)
        path = self.checks / filename
        path.write_text(json.dumps(raw), encoding="utf-8")
        return path

    def failing_step(self):
        return make_step("ping", "${JW_CLI_BASE}/status/500", expect={"status": 200})

    def write_env(self, extra: str = ""):
        self.env_file.write_text(f"JW_CLI_BASE={self.base}\n{extra}", encoding="utf-8")


class CliBasicTests(CliTestBase):
    def test_version_flag(self):
        code, out, err = self.run_cli(["--version"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "journeywatch 1.0.0 (llnzfr)")
        self.assertEqual(err, "")

    def test_no_args_exits_with_usage_error(self):
        code, out, err = self.run_cli([])
        self.assertEqual(code, 2)
        self.assertIn("usage: journeywatch", err)

    def test_unknown_command(self):
        code, _, err = self.run_cli(["nope"])
        self.assertEqual(code, 2)

    def test_validate_success_and_json(self):
        self.write_check()
        code, out, _ = self.run_cli(["validate", str(self.checks)])
        self.assertEqual(code, 0)
        self.assertIn("OK   cli-check", out)
        self.assertIn("1 valid, 0 invalid", out)
        code, out, _ = self.run_cli(["validate", str(self.checks), "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertEqual(data["errors"], [])
        self.assertEqual(len(data["valid"]), 1)
        entry = data["valid"][0]
        self.assertEqual(entry["name"], "cli-check")
        self.assertEqual(entry["file"], "check.json")
        self.assertEqual(entry["steps"], 1)
        self.assertEqual(len(entry["digest"]), 64)

    def test_validate_directory_with_errors(self):
        self.write_check()
        (self.checks / "bad.yaml").write_text("version: 1\nname: bad\nsteps: []\n", encoding="utf-8")
        code, out, err = self.run_cli(["validate", str(self.checks)])
        self.assertEqual(code, 1)
        self.assertIn("OK   cli-check", out)
        self.assertIn("FAIL bad.yaml", err)
        self.assertIn("steps must be a non-empty list", err)
        code, out, _ = self.run_cli(["validate", str(self.checks), "--json"])
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        self.assertEqual(len(data["valid"]), 1)
        self.assertEqual(len(data["errors"]), 1)

    def test_validate_single_file_and_empty_and_missing(self):
        path = self.write_check()
        code, out, _ = self.run_cli(["validate", str(path)])
        self.assertEqual(code, 0)
        self.assertIn("OK   cli-check", out)
        empty = self.root / "empty"
        empty.mkdir()
        code, out, err = self.run_cli(["validate", str(empty)])
        self.assertEqual(code, 1)
        self.assertIn("no check files found", err)
        code, _, err = self.run_cli(["validate", str(self.root / "missing")])
        self.assertEqual(code, 2)
        self.assertIn("checks path not found", err)

    def test_invalid_single_file(self):
        path = self.checks / "broken.json"
        path.write_text("{bad json", encoding="utf-8")
        code, out, err = self.run_cli(["validate", str(path), "--json"])
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        self.assertEqual(data["valid"], [])
        self.assertEqual(data["errors"][0]["file"], "broken.json")


class CliTestCommandTests(CliTestBase):
    def test_test_command_success_with_env_file(self):
        self.write_check()
        code, out, err = self.run_cli(["test", str(self.checks), "--env-file", str(self.env_file)])
        self.assertEqual(code, 0, err)
        self.assertIn("PASS cli-check", out)
        self.assertIn("ok   ping (GET) status=200", out)
        self.assertIn("all checks passed", out)

    def test_test_command_json_failure(self):
        self.write_check(steps=[self.failing_step()])
        code, out, _ = self.run_cli(["test", str(self.checks), "--env-file", str(self.env_file), "--json"])
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        result = data["results"][0]["result"]
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_step"], "ping")
        self.assertIn("status 500", result["error"])
        self.assertEqual(result["steps"][0]["status_code"], 500)

    def test_test_command_prints_step_failure(self):
        self.write_check(steps=[self.failing_step()])
        code, out, _ = self.run_cli(["test", str(self.checks), "--env-file", str(self.env_file)])
        self.assertEqual(code, 1)
        self.assertIn("FAIL cli-check", out)
        self.assertIn("fail ping (GET) status=500", out)
        self.assertIn("one or more checks failed", out)

    def test_test_command_missing_env_is_check_failure_not_usage_error(self):
        self.write_check()
        self.write_env()
        code, out, _ = self.run_cli(["test", str(self.checks)], env={"JW_CLI_BASE": ""})
        # Setting the variable to an empty string makes the URL invalid -> check failure.
        self.assertEqual(code, 1)
        code, out, err = self.run_cli(["test", str(self.checks)], env={"JW_CLI_BASE": ""})
        self.assertNotIn("Traceback", err)

    def test_test_command_process_env_wins_over_file(self):
        self.write_check()
        self.env_file.write_text("JW_CLI_BASE=http://127.0.0.1:9\n", encoding="utf-8")
        code, out, err = self.run_cli(["test", str(self.checks), "--env-file", str(self.env_file)], env={"JW_CLI_BASE": self.base})
        self.assertEqual(code, 0, out + err)

    def test_test_command_missing_or_invalid_env_file(self):
        self.write_check()
        code, out, err = self.run_cli(["test", str(self.checks), "--env-file", str(self.root / "nope.env")])
        self.assertEqual(code, 2)
        self.assertIn("env file not found", err)
        bad = self.root / "bad.env"
        bad.write_text("GOOD=1\nTHIS IS NOT VALID\nSECRET_SHOULD_NOT_LEAK=supersecret-value\n", encoding="utf-8")
        code, out, err = self.run_cli(["test", str(self.checks), "--env-file", str(bad)])
        self.assertEqual(code, 2)
        self.assertIn("env file line 2", err)
        self.assertNotIn("supersecret-value", err + out)

    def test_test_command_with_invalid_check_reports_both(self):
        self.write_check()
        (self.checks / "bad.json").write_text('{"version": 1}', encoding="utf-8")
        code, out, err = self.run_cli(["test", str(self.checks), "--env-file", str(self.env_file), "--json"])
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(len(data["errors"]), 1)


class CliRunAndStateTests(CliTestBase):
    def test_run_success_creates_db_and_status_history(self):
        self.write_check()
        code, out, err = self.run_cli(["run", str(self.checks), "--db", self.db, "--env-file", str(self.env_file)])
        self.assertEqual(code, 0, out + err)
        self.assertIn("PASS cli-check  state=up", out)
        self.assertIn("all checks passed", out)
        self.assertTrue(Path(self.db).exists())
        code, out, _ = self.run_cli(["status", "--db", self.db, "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(len(data["checks"]), 1)
        summary = data["checks"][0]
        self.assertEqual(summary["name"], "cli-check")
        self.assertEqual(summary["status"], "up")
        self.assertEqual(summary["runs_in_window"], 1)
        self.assertEqual(summary["uptime_pct"], 100.0)
        code, out, _ = self.run_cli(["status", "--db", self.db])
        self.assertEqual(code, 0)
        self.assertIn("cli-check", out)
        self.assertIn("UP", out)
        code, out, _ = self.run_cli(["status", "cli-check", "--db", self.db])
        self.assertEqual(code, 0)
        self.assertIn("ok   ping", out)
        code, out, _ = self.run_cli(["history", "cli-check", "--db", self.db, "--json"])
        self.assertEqual(code, 0)
        history = json.loads(out)
        self.assertEqual(len(history["runs"]), 1)
        self.assertTrue(history["runs"][0]["ok"])
        self.assertEqual(history["runs"][0]["steps"][0]["id"], "ping")
        code, out, _ = self.run_cli(["history", "cli-check", "--db", self.db])
        self.assertEqual(code, 0)
        self.assertIn("PASS", out)
        self.assertIn("ok   ping", out)
        code, out, _ = self.run_cli(["alerts", "--db", self.db])
        self.assertEqual(code, 0)
        self.assertIn("no alerts recorded", out)

    def test_run_json_output(self):
        self.write_check()
        code, out, _ = self.run_cli(["run", str(self.checks), "--db", self.db, "--env-file", str(self.env_file), "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertEqual(data["errors"], [])
        self.assertEqual(data["deliveries"], [])
        entry = data["checks"][0]
        self.assertEqual(entry["name"], "cli-check")
        self.assertEqual(entry["status"], "up")
        self.assertEqual(entry["previous_status"], "pending")
        self.assertIsNone(entry["event"])
        self.assertIsNone(entry["alert"])
        self.assertEqual(entry["run_id"], 1)
        self.assertTrue(entry["ok"])
        self.assertEqual(entry["steps"][0]["id"], "ping")

    def test_run_failure_threshold_and_recovery(self):
        self.write_check(steps=[self.failing_step()], failure_threshold=1, success_threshold=1)
        code, out, _ = self.run_cli(["run", str(self.checks), "--db", self.db, "--env-file", str(self.env_file)])
        self.assertEqual(code, 1)
        self.assertIn("FAIL cli-check", out)
        self.assertIn("state=down event=check.failed", out)
        self.assertIn("alert #1 check.failed queued (pending)", out)
        self.assertIn("one or more checks failed", out)
        code, out, _ = self.run_cli(["alerts", "--db", self.db])
        self.assertEqual(code, 0)
        self.assertIn("check.failed", out)
        self.assertIn("pending", out)
        self.assertIn("attempts=0", out)
        code, out, _ = self.run_cli(["alerts", "--db", self.db, "--json"])
        alerts = json.loads(out)["alerts"]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["event"], "check.failed")
        self.assertEqual(alerts[0]["payload"]["state"]["status"], "down")
        self.assertEqual(alerts[0]["payload"]["state"]["previous_status"], "pending")
        # Second failure while down: no duplicate alert.
        code, out, _ = self.run_cli(["run", str(self.checks), "--db", self.db, "--env-file", str(self.env_file), "--json"])
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertEqual(data["checks"][0]["status"], "down")
        self.assertIsNone(data["checks"][0]["event"])
        self.assertIsNone(data["checks"][0]["alert"])
        self.assertEqual(len(json.loads(self.run_cli(["alerts", "--db", self.db, "--json"])[1])["alerts"]), 1)
        # Recover.
        self.write_check()
        code, out, _ = self.run_cli(["run", str(self.checks), "--db", self.db, "--env-file", str(self.env_file)])
        self.assertEqual(code, 0)
        self.assertIn("state=up event=check.resolved", out)
        alerts = json.loads(self.run_cli(["alerts", "--db", self.db, "--json"])[1])["alerts"]
        self.assertEqual(len(alerts), 2)
        self.assertEqual({a["event"] for a in alerts}, {"check.failed", "check.resolved"})
        code, out, _ = self.run_cli(["status", "cli-check", "--db", self.db, "--json"])
        info = json.loads(out)
        self.assertEqual(info["check"]["status"], "up")
        self.assertEqual(len(info["last_run"]["steps"]), 1)

    def test_run_retries_pending_alerts_even_when_check_passes(self):
        hook = HookServer().start()
        self.addCleanup(hook.stop)
        self.write_check(steps=[self.failing_step()], failure_threshold=1)
        config = self.root / "config.json"
        config.write_text(json.dumps({
            "database": self.db,
            "webhook": {"url": hook.url, "secret_env": "JW_HOOK_SECRET", "timeout_seconds": 2},
        }), encoding="utf-8")
        # First run without the webhook secret -> pending alert, hook not called.
        code, out, _ = self.run_cli(["run", str(self.checks), "--config", str(config), "--env-file", str(self.env_file)])
        self.assertEqual(code, 1)
        self.assertIn("pending:", out)
        self.assertIn("JW_HOOK_SECRET", out)
        self.assertEqual(hook.count(), 0)
        alert = json.loads(self.run_cli(["alerts", "--db", self.db, "--json"])[1])["alerts"][0]
        self.assertEqual(alert["status"], "pending")
        self.assertEqual(alert["attempts"], 1)
        self.assertIn("JW_HOOK_SECRET", alert["last_error"])
        # Healthy check + secret present: the queued alert is delivered on the next run.
        self.write_check()
        self.write_env("JW_HOOK_SECRET=cli-hook-secret\n")
        code, out, _ = self.run_cli(["run", str(self.checks), "--config", str(config), "--env-file", str(self.env_file)])
        self.assertEqual(code, 0, out)
        self.assertIn("webhook alert #1 check.failed delivered", out)
        self.assertIn("webhook alert #2 check.resolved delivered", out)
        # The healthy run recovers the check, so the outbox delivers the retried
        # failure alert and the new recovery alert in the same dispatch pass.
        self.assertEqual(hook.count(), 2)
        self.assertEqual({r["headers"]["x-journeywatch-event"] for r in hook.requests}, {"check.failed", "check.resolved"})
        alerts = {a["event"]: a for a in json.loads(self.run_cli(["alerts", "--db", self.db, "--json"])[1])["alerts"]}
        self.assertEqual(alerts["check.failed"]["status"], "delivered")
        self.assertEqual(alerts["check.failed"]["attempts"], 2)
        self.assertIsNone(alerts["check.failed"]["last_error"])
        self.assertEqual(alerts["check.resolved"]["status"], "delivered")
        self.assertEqual(alerts["check.resolved"]["attempts"], 1)
        request = next(r for r in hook.requests if r["headers"]["x-journeywatch-event"] == "check.failed")
        ts = request["headers"]["x-journeywatch-timestamp"]
        self.assertEqual(request["headers"]["x-journeywatch-signature"], manual_signature("cli-hook-secret", ts, request["body"]))

    def test_config_database_relative_and_db_override(self):
        self.write_check()
        cfg_dir = self.root / "cfg"
        cfg_dir.mkdir()
        config = cfg_dir / "config.json"
        config.write_text(json.dumps({"database": "from-config.db"}), encoding="utf-8")
        code, out, err = self.run_cli(["run", str(self.checks), "--config", str(config), "--env-file", str(self.env_file)])
        self.assertEqual(code, 0, out + err)
        self.assertTrue((cfg_dir / "from-config.db").exists())
        other = self.root / "override.db"
        code, out, err = self.run_cli(["run", str(self.checks), "--config", str(config), "--db", str(other), "--env-file", str(self.env_file)])
        self.assertEqual(code, 0, out + err)
        self.assertTrue(other.exists())
        code, out, _ = self.run_cli(["status", "--config", str(config), "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)["checks"]), 1)

    def test_run_errors(self):
        path = self.write_check()
        code, _, err = self.run_cli(["run", str(self.root / "missing"), "--db", self.db])
        self.assertEqual(code, 2)
        self.assertIn("checks path not found", err)
        code, _, err = self.run_cli(["run", str(self.checks), "--db", self.db, "--config", str(self.root / "missing.json")])
        self.assertEqual(code, 2)
        bad_cfg = self.root / "bad.json"
        bad_cfg.write_text("{oops", encoding="utf-8")
        code, _, err = self.run_cli(["run", str(self.checks), "--db", self.db, "--config", str(bad_cfg)])
        self.assertEqual(code, 2)
        self.assertIn("config is not valid JSON", err)
        invalid_dir = self.root / "invalid"
        invalid_dir.mkdir()
        (invalid_dir / "bad.json").write_text('{"version": 2, "name": "x"}', encoding="utf-8")
        fresh_db = self.root / "fresh.db"
        code, out, err = self.run_cli(["run", str(invalid_dir), "--db", str(fresh_db)])
        self.assertEqual(code, 1)
        self.assertIn("FAIL bad.json", err)
        self.assertFalse(fresh_db.exists())

    def test_state_queries_errors(self):
        self.write_check()
        missing_db = str(self.root / "missing.db")
        for argv in (["status", "--db", missing_db], ["history", "cli-check", "--db", missing_db], ["alerts", "--db", missing_db]):
            with self.subTest(argv=argv):
                code, _, err = self.run_cli(argv)
                self.assertEqual(code, 2)
                self.assertIn("database not found", err)
        self.run_cli(["run", str(self.checks), "--db", self.db, "--env-file", str(self.env_file)])
        for argv in (["status", "nope", "--db", self.db], ["history", "nope", "--db", self.db], ["alerts", "nope", "--db", self.db]):
            with self.subTest(argv=argv):
                code, _, err = self.run_cli(argv)
                self.assertEqual(code, 2)
                self.assertIn("unknown check: nope", err)

    def test_status_empty_database(self):
        from journeywatch.storage import Store
        Store(self.db)
        code, out, _ = self.run_cli(["status", "--db", self.db])
        self.assertEqual(code, 0)
        self.assertIn("no checks registered", out)
        code, out, _ = self.run_cli(["status", "--db", self.db, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"checks": []})


class CliServeTests(CliTestBase):
    def test_serve_missing_directory_or_bad_config(self):
        code, _, err = self.run_cli(["serve", str(self.root / "missing"), "--db", self.db])
        self.assertEqual(code, 2)
        self.assertIn("checks directory not found", err)
        bad_cfg = self.root / "bad.json"
        bad_cfg.write_text('{"port": 70000}', encoding="utf-8")
        code, _, err = self.run_cli(["serve", str(self.checks), "--config", str(bad_cfg)])
        self.assertEqual(code, 2)
        self.assertIn("port", err)

    def _wait_http(self, url: str, timeout: float = 6.0):
        deadline = time.monotonic() + timeout
        last_error = None
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=1) as response:
                    return json.loads(response.read().decode("utf-8"))
            except Exception as exc:  # server not ready yet
                last_error = exc
                time.sleep(0.1)
        raise AssertionError(f"server did not answer {url}: {last_error}")

    def _spawn_serve(self, *extra):
        port = free_port()
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "src")
        cmd = [sys.executable, "-m", "journeywatch", "serve", str(self.checks), "--db", self.db, "--port", str(port), *extra]
        proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self._kill_proc, proc)
        base = f"http://127.0.0.1:{port}"
        return proc, base

    def _kill_proc(self, proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if proc.stderr:
            proc.stderr.close()

    def test_serve_no_scheduler_serves_dashboard(self):
        self.write_check()
        proc, base = self._spawn_serve("--no-scheduler")
        health = self._wait_http(base + "/api/health")
        self.assertTrue(health["ok"])
        status = self._wait_http(base + "/api/status")
        self.assertEqual([c["name"] for c in status["checks"]], ["cli-check"])
        self.assertEqual(status["checks"][0]["status"], "pending")
        self.assertFalse(status["scheduler"]["running"])
        with urllib.request.urlopen(base + "/", timeout=3) as response:
            html = response.read().decode("utf-8")
        self.assertIn("journeywatch", html)
        self.assertIsNone(proc.poll())

    def test_serve_with_scheduler_runs_checks(self):
        self.write_check(interval_seconds=0.2)
        config = self.root / "serve-config.json"
        config.write_text(json.dumps({"database": self.db, "jitter_fraction": 0.0, "reload_seconds": 5, "retention_days": 30}), encoding="utf-8")
        proc, base = self._spawn_serve("--config", str(config), "--env-file", str(self.env_file))
        deadline = time.monotonic() + 8.0
        saw_up = False
        while time.monotonic() < deadline:
            status = self._wait_http(base + "/api/status")
            if status["checks"] and status["checks"][0]["status"] == "up" and status["checks"][0]["runs_in_window"] >= 1:
                saw_up = True
                break
            time.sleep(0.15)
        self.assertTrue(saw_up, "scheduler did not run the check while serving")
        self.assertTrue(status["scheduler"]["running"])
        history = self._wait_http(base + "/api/history?check=cli-check")
        self.assertGreaterEqual(len(history["runs"]), 1)
        self.assertTrue(history["runs"][0]["ok"])
        self.assertIsNone(proc.poll())


if __name__ == "__main__":
    unittest.main()
