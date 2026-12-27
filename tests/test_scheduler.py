import json
import tempfile
import time
import unittest
from pathlib import Path

from journeywatch.scheduler import Scheduler
from journeywatch.storage import Store
from tests.helpers import HookServer, TestAPI, make_raw_check, make_step


def manual_signature(secret: str, timestamp: str, body: bytes) -> str:
    import hashlib
    import hmac
    return "sha256=" + hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + body, hashlib.sha256).hexdigest()


def wait_for(predicate, timeout: float = 4.0, interval: float = 0.03) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class SchedulerTestBase(unittest.TestCase):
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
        self.dir = Path(self.tmp.name) / "checks"
        self.dir.mkdir()
        self.db_path = str(Path(self.tmp.name) / "jw.db")
        self.store = Store(self.db_path)
        self.logs = []

    def config(self, **overrides):
        config = {
            "database": self.db_path,
            "host": "127.0.0.1",
            "port": 0,
            "jitter_fraction": 0.0,
            "max_workers": 2,
            "reload_seconds": 60.0,
            "retention_days": 30,
            "webhook": None,
        }
        config.update(overrides)
        return config

    def write_check(self, filename: str, radius_ok: bool = True, **overrides):
        name = overrides.pop("name", "sched-check")
        interval = overrides.pop("interval_seconds", 0.2)
        steps = overrides.pop("steps", [make_step("ping", f"{self.base}/health")])
        raw = make_raw_check(steps, name=name, interval_seconds=interval, timeout_seconds=2, **overrides)
        path = self.dir / filename
        path.write_text(json.dumps(raw), encoding="utf-8")
        return path


class SchedulerLifecycleTests(SchedulerTestBase):
    def test_start_runs_immediately_and_repeats(self):
        self.write_check("a.json", interval_seconds=0.2)
        scheduler = Scheduler(str(self.dir), self.store, self.config(), environ={}, logger=self.logs.append)
        self.addCleanup(scheduler.stop)
        scheduler.start()
        self.assertTrue(scheduler.is_running)
        self.assertTrue(wait_for(lambda: len(self.store.recent_runs("sched-check")) >= 2))
        runs = self.store.recent_runs("sched-check")
        self.assertTrue(all(run["ok"] for run in runs))
        summary = self.store.get_check_summary("sched-check")
        self.assertEqual(summary["status"], "up")
        self.assertTrue(any("check sched-check: ok state=up" in line for line in self.logs))
        scheduler.stop()
        self.assertFalse(scheduler.is_running)
        count_after_stop = len(self.store.recent_runs("sched-check"))
        time.sleep(0.25)
        self.assertEqual(len(self.store.recent_runs("sched-check")), count_after_stop)

    def test_start_missing_directory_raises(self):
        scheduler = Scheduler(str(self.dir / "missing"), self.store, self.config(), environ={})
        self.addCleanup(scheduler.stop)
        with self.assertRaises(FileNotFoundError):
            scheduler.start()
        self.assertFalse(scheduler.is_running)

    def test_empty_directory_is_valid(self):
        scheduler = Scheduler(str(self.dir), self.store, self.config(), environ={}, logger=self.logs.append)
        self.addCleanup(scheduler.stop)
        scheduler.start()
        self.assertTrue(wait_for(lambda: scheduler.snapshot()["loaded"]))
        snapshot = scheduler.snapshot()
        self.assertEqual(snapshot["checks"], [])
        self.assertEqual(snapshot["reload_errors"], [])
        self.assertEqual(self.store.list_checks(), [])
        scheduler.stop()

    def test_start_twice_and_stop_twice(self):
        self.write_check("a.json", interval_seconds=5)
        scheduler = Scheduler(str(self.dir), self.store, self.config(), environ={})
        self.addCleanup(scheduler.stop)
        first = scheduler.start()
        second = scheduler.start()
        self.assertIs(first, second)
        self.assertTrue(scheduler.is_running)
        scheduler.stop()
        scheduler.stop()
        self.assertFalse(scheduler.is_running)

    def test_stop_without_start_is_safe(self):
        scheduler = Scheduler(str(self.dir), self.store, self.config(), environ={})
        scheduler.stop()
        self.assertFalse(scheduler.is_running)
        with self.assertRaises(RuntimeError):
            scheduler.start()

    def test_snapshot_fields(self):
        self.write_check("a.json", interval_seconds=30)
        scheduler = Scheduler(str(self.dir), self.store, self.config(), environ={})
        self.addCleanup(scheduler.stop)
        scheduler.reload()
        snapshot = scheduler.snapshot()
        self.assertFalse(snapshot["running"])
        self.assertTrue(snapshot["loaded"])
        self.assertEqual(len(snapshot["checks"]), 1)
        item = snapshot["checks"][0]
        self.assertEqual(item["name"], "sched-check")
        self.assertEqual(item["interval_seconds"], 30.0)
        self.assertGreaterEqual(item["next_due_seconds"], 0.0)
        self.assertFalse(item["in_flight"])
        self.assertEqual(snapshot["reload_errors"], [])


class SchedulerReloadTests(SchedulerTestBase):
    def test_reload_reports_invalid_and_duplicate_checks(self):
        self.write_check("aa-good.json", name="good-check")
        (self.dir / "broken.json").write_text('{"version": 1, "name": "broken-check"}', encoding="utf-8")
        (self.dir / "zz-dupe.json").write_text(json.dumps(make_raw_check(
            [make_step("ping", f"{self.base}/health")], name="good-check")), encoding="utf-8")
        scheduler = Scheduler(str(self.dir), self.store, self.config(), environ={}, logger=self.logs.append)
        self.addCleanup(scheduler.stop)
        scheduler.reload()
        self.assertEqual([c["name"] for c in scheduler.loaded_checks()], ["good-check"])
        errors = scheduler.snapshot()["reload_errors"]
        self.assertEqual(len(errors), 2)
        files = {err["file"] for err in errors}
        self.assertEqual(files, {"broken.json", "zz-dupe.json"})
        self.assertEqual(self.store.list_checks(), ["good-check"])
        self.assertTrue(any("check reload skipped" in line for line in self.logs))
        # Fix the directory: remove bad files, add a second valid check.
        (self.dir / "broken.json").unlink()
        (self.dir / "zz-dupe.json").unlink()
        self.write_check("second.yaml.json", name="second-check")
        scheduler.reload()
        self.assertEqual(scheduler.snapshot()["reload_errors"], [])
        self.assertEqual([c["name"] for c in scheduler.loaded_checks()], ["good-check", "second-check"])
        self.assertEqual(self.store.list_checks(), ["good-check", "second-check"])

    def test_reload_adds_new_check_and_drops_removed_from_schedule(self):
        first = self.write_check("alpha.json", name="alpha-check", interval_seconds=0.2)
        scheduler = Scheduler(str(self.dir), self.store, self.config(reload_seconds=0.2), environ={}, logger=self.logs.append)
        self.addCleanup(scheduler.stop)
        scheduler.start()
        self.assertTrue(wait_for(lambda: len(self.store.recent_runs("alpha-check")) >= 1))
        self.write_check("beta.json", name="beta-check", interval_seconds=2)
        first.unlink()
        self.assertTrue(wait_for(lambda: any(c["name"] == "beta-check" for c in scheduler.loaded_checks())))
        self.assertFalse(any(c["name"] == "alpha-check" for c in scheduler.loaded_checks()))
        self.assertTrue(wait_for(lambda: len(self.store.recent_runs("beta-check")) >= 1, timeout=3.0))
        self.assertEqual(set(self.store.list_checks()), {"alpha-check", "beta-check"})
        self.assertGreaterEqual(len(self.store.recent_runs("alpha-check")), 1)
        scheduler.stop()

    def test_reload_error_when_directory_disappears_is_reported(self):
        self.write_check("alpha.json", name="alpha-check", interval_seconds=5)
        scheduler = Scheduler(str(self.dir), self.store, self.config(reload_seconds=60), environ={}, logger=self.logs.append)
        self.addCleanup(scheduler.stop)
        scheduler.reload()
        (self.dir / "alpha.json").unlink()
        self.dir.rmdir()
        scheduler.tick(now_mono=time.monotonic() + 61.0)
        errors = scheduler.snapshot()["reload_errors"]
        self.assertEqual(errors, [{"file": "", "error": "checks directory is unavailable"}])
        self.assertEqual([c["name"] for c in scheduler.loaded_checks()], ["alpha-check"])
        self.assertTrue(any("check reload failed" in line for line in self.logs))
        scheduler.stop()
        self.assertEqual(len(self.store.recent_runs("alpha-check")), 1)


class SchedulerTimingTests(SchedulerTestBase):
    def test_jitter_delay_values(self):
        class Rng:
            def __init__(self, value):
                self.value = value

            def random(self):
                return self.value

        self.write_check("a.json", interval_seconds=10)
        scheduler = Scheduler(str(self.dir), self.store, self.config(jitter_fraction=0.5), environ={}, rng=Rng(0.0))
        self.addCleanup(scheduler.stop)
        self.assertEqual(scheduler._next_delay(10.0), 10.0)
        scheduler._rng = Rng(1.0)
        self.assertEqual(scheduler._next_delay(10.0), 15.0)
        scheduler._rng = Rng(0.5)
        self.assertAlmostEqual(scheduler._next_delay(0.2), 0.25)
        no_jitter = Scheduler(str(self.dir), self.store, self.config(jitter_fraction=0.0), environ={}, rng=Rng(1.0))
        self.addCleanup(no_jitter.stop)
        self.assertEqual(no_jitter._next_delay(3.0), 3.0)

    def test_in_flight_prevents_overlap(self):
        step = make_step("slow", f"{self.base}/slow?ms=500")
        self.write_check("slow.json", name="slow-check", interval_seconds=0.1, steps=[step])
        scheduler = Scheduler(str(self.dir), self.store, self.config(max_workers=2), environ={}, logger=self.logs.append)
        self.addCleanup(scheduler.stop)
        scheduler.reload()
        first = scheduler.tick()
        self.assertEqual(first, ["slow-check"])
        snapshot = scheduler.snapshot()
        self.assertTrue(snapshot["checks"][0]["in_flight"])
        time.sleep(0.15)
        second = scheduler.tick()
        self.assertEqual(second, [])
        scheduler.stop()
        self.assertEqual(len(self.store.recent_runs("slow-check")), 1)
        self.assertTrue(self.store.recent_runs("slow-check")[0]["ok"])

    def test_max_workers_config_limits_pool(self):
        self.write_check("a.json", name="alpha-check", interval_seconds=5)
        self.write_check("b.json", name="beta-check", interval_seconds=5)
        scheduler = Scheduler(str(self.dir), self.store, self.config(max_workers=1), environ={})
        self.addCleanup(scheduler.stop)
        self.assertEqual(scheduler._executor._max_workers, 1)
        scheduler.reload()
        submitted = scheduler.tick()
        self.assertEqual(sorted(submitted), ["alpha-check", "beta-check"])
        self.assertTrue(wait_for(lambda: len(self.store.history()) >= 2, timeout=4.0))
        scheduler.stop()
        self.assertEqual(len(self.store.history()), 2)


class SchedulerAlertTests(SchedulerTestBase):
    def setUp(self):
        super().setUp()
        self.hook = HookServer().start()
        self.addCleanup(self.hook.stop)
        self.secret = "scheduler-hook-secret"
        self.webhook = {"url": self.hook.url, "secret_env": "JW_HOOK_SECRET", "timeout_seconds": 2}
        self.environ = {"JW_HOOK_SECRET": self.secret}

    def test_scheduler_handles_failure_and_recovery_events(self):
        failing = [make_step("ping", f"{self.base}/status/500", expect={"status": 200})]
        self.write_check("alert.json", name="alert-check", interval_seconds=0.2, failure_threshold=1, success_threshold=1, steps=failing)
        config = self.config(webhook=self.webhook)
        scheduler = Scheduler(str(self.dir), self.store, config, environ=self.environ, logger=self.logs.append)
        self.addCleanup(scheduler.stop)
        scheduler.start()
        self.assertTrue(wait_for(lambda: len(self.store.list_alerts()) >= 1 and self.store.list_alerts()[0]["status"] == "delivered"))
        self.assertEqual(self.hook.count(), 1)
        first = self.hook.requests[0]
        self.assertEqual(first["headers"]["x-journeywatch-event"], "check.failed")
        timestamp = first["headers"]["x-journeywatch-timestamp"]
        self.assertEqual(first["headers"]["x-journeywatch-signature"], manual_signature(self.secret, timestamp, first["body"]))
        self.assertEqual(json.loads(first["body"])["state"]["status"], "down")
        self.assertEqual(self.store.get_check_summary("alert-check")["status"], "down")
        # Replace the check with a healthy step on the same name -> recovery alert.
        self.write_check("alert.json", name="alert-check", interval_seconds=0.2, failure_threshold=1, success_threshold=1)
        scheduler.reload()
        self.assertTrue(wait_for(lambda: len(self.store.list_alerts()) >= 2 and all(a["status"] == "delivered" for a in self.store.list_alerts()), timeout=4.0))
        alerts = self.store.list_alerts()
        self.assertEqual({a["event"] for a in alerts}, {"check.failed", "check.resolved"})
        self.assertTrue(all(a["status"] == "delivered" for a in alerts))
        self.assertEqual(self.hook.count(), 2)
        second = self.hook.requests[1]
        self.assertEqual(second["headers"]["x-journeywatch-event"], "check.resolved")
        self.assertEqual(json.loads(second["body"])["state"]["previous_status"], "down")
        self.assertEqual(self.store.get_check_summary("alert-check")["status"], "up")
        self.assertTrue(any("event=check.failed" in line for line in self.logs))
        self.assertTrue(any("event=check.resolved" in line for line in self.logs))
        scheduler.stop()
        raw_db = Path(self.db_path).read_bytes()
        self.assertNotIn(self.secret.encode("utf-8"), raw_db)

    def test_missing_webhook_secret_keeps_alert_pending(self):
        failing = [make_step("ping", f"{self.base}/status/500", expect={"status": 200})]
        self.write_check("alert.json", name="alert-check", interval_seconds=0.2, failure_threshold=1, steps=failing)
        config = self.config(webhook=self.webhook)
        scheduler = Scheduler(str(self.dir), self.store, config, environ={}, logger=self.logs.append)
        self.addCleanup(scheduler.stop)
        scheduler.start()
        self.assertTrue(wait_for(lambda: len(self.store.list_alerts()) >= 1 and self.store.list_alerts()[0]["attempts"] >= 1))
        alert = self.store.list_alerts()[0]
        self.assertEqual(alert["status"], "pending")
        self.assertIn("JW_HOOK_SECRET", alert["last_error"])
        self.assertEqual(self.hook.count(), 0)
        scheduler.stop()

    def test_bad_webhook_url_env_keeps_alert_pending(self):
        failing = [make_step("ping", f"{self.base}/status/500", expect={"status": 200})]
        self.write_check("alert.json", name="alert-check", interval_seconds=0.2, failure_threshold=1, steps=failing)
        webhook = {"url": "${MISSING_HOOK_URL}", "secret_env": "JW_HOOK_SECRET", "timeout_seconds": 2}
        config = self.config(webhook=webhook)
        scheduler = Scheduler(str(self.dir), self.store, config, environ={"JW_HOOK_SECRET": self.secret}, logger=self.logs.append)
        self.addCleanup(scheduler.stop)
        scheduler.start()
        self.assertTrue(wait_for(lambda: len(self.store.list_alerts()) >= 1 and self.store.list_alerts()[0]["attempts"] >= 1))
        alert = self.store.list_alerts()[0]
        self.assertEqual(alert["status"], "pending")
        self.assertIn("MISSING_HOOK_URL", alert["last_error"])
        self.assertNotIn(self.secret, alert["last_error"])
        scheduler.stop()


if __name__ == "__main__":
    unittest.main()
