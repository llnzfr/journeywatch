import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from journeywatch.storage import Store
from journeywatch.util import utc_now_iso
from tests.helpers import fake_run, make_check, make_step


def iso(seconds_offset: float = 0.0) -> str:
    return utc_now_iso(time.time() + seconds_offset)


class StorageTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = str(Path(self.tmp.name) / "nested" / "journeywatch.db")
        self.store = Store(self.db_path)

    def make(self, name="demo-check", **overrides):
        return make_check([make_step("step", "http://example.test/health")], name=name, **overrides)

    def record(self, check, ok, when, **result_kwargs):
        result = fake_run(check["name"], ok, when, **result_kwargs)
        return self.store.record_run(check, result, now=when)


class StoreBasicsTests(StorageTestCase):
    def test_wal_mode_and_schema_created(self):
        conn = sqlite3.connect(self.db_path)
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
        self.assertEqual(mode.lower(), "wal")
        self.assertTrue({"checks", "check_state", "runs", "alerts"} <= tables)

    def test_register_check_creates_pending_state(self):
        check = self.make()
        self.store.register_check(check, filename="demo.yaml", now="2026-12-27T10:00:00Z")
        self.assertEqual(self.store.list_checks(), ["demo-check"])
        summary = self.store.get_check_summary("demo-check")
        self.assertEqual(summary["status"], "pending")
        self.assertEqual(summary["status_since"], "2026-12-27T10:00:00Z")
        self.assertEqual(summary["consecutive_failures"], 0)
        self.assertEqual(summary["consecutive_successes"], 0)
        self.assertIsNone(summary["last_run_at"])
        self.assertIsNone(summary["last_ok"])
        self.assertIsNone(summary["uptime_pct"])
        self.assertEqual(summary["runs_in_window"], 0)
        self.assertEqual(summary["filename"], "demo.yaml")
        self.assertEqual(summary["tags"], [])
        self.assertEqual(summary["interval_seconds"], 60.0)
        self.assertEqual(summary["failure_threshold"], 2)
        self.assertEqual(summary["success_threshold"], 1)
        self.assertEqual(len(summary["config_digest"]), 64)

    def test_reregister_preserves_state_and_updates_config(self):
        first = self.make(interval_seconds=60)
        self.store.register_check(first, filename="a.yaml", now="2026-12-27T10:00:00Z")
        self.record(first, True, "2026-12-27T10:01:00Z")
        second = self.make(interval_seconds=30, tags=["new"])
        self.store.register_check(second, filename="b.yaml", now="2026-12-27T10:02:00Z")
        summary = self.store.get_check_summary("demo-check")
        self.assertEqual(summary["status"], "up")
        self.assertEqual(summary["interval_seconds"], 30.0)
        self.assertEqual(summary["tags"], ["new"])
        self.assertEqual(summary["filename"], "b.yaml")
        self.assertNotEqual(summary["config_digest"], self.store.get_check_summary("demo-check")["config_digest"] + "x")
        self.assertNotEqual(summary["config_updated_at"], "2026-12-27T10:00:00Z")
        self.assertEqual(len(self.store.list_checks()), 1)

    def test_record_run_auto_registers_and_persists_fields(self):
        check = self.make()
        transition = self.record(check, False, "2026-12-27T10:00:00Z", failed_step="step", error="boom")
        self.assertEqual(transition["run_id"], 1)
        self.assertEqual(transition["status"], "pending")
        summary = self.store.get_check_summary("demo-check")
        self.assertEqual(summary["last_ok"], False)
        self.assertEqual(summary["last_error"], "boom")
        self.assertEqual(summary["last_failed_step"], "step")
        self.assertEqual(summary["last_duration_ms"], 12.5)
        self.assertEqual(summary["last_run_at"], "2026-12-27T10:00:00Z")
        run = self.store.get_run(1)
        self.assertEqual(run["check"], "demo-check")
        self.assertFalse(run["ok"])
        self.assertEqual(run["failed_step"], "step")
        self.assertEqual(run["error"], "boom")
        self.assertEqual(run["steps"][0]["id"], "step")
        self.assertIsNone(self.store.get_run(999))

    def test_list_checks_sorted_and_history_across_checks(self):
        a = self.make(name="zeta")
        b = self.make(name="alpha")
        self.record(a, True, "2026-12-27T10:00:00Z")
        self.record(b, True, "2026-12-27T10:01:00Z")
        self.record(a, False, "2026-12-27T10:02:00Z")
        self.assertEqual(self.store.list_checks(), ["alpha", "zeta"])
        history = self.store.history()
        self.assertEqual([run["check"] for run in history], ["zeta", "alpha", "zeta"])
        self.assertEqual([run["id"] for run in self.store.recent_runs("zeta")], [3, 1])
        self.assertEqual(len(self.store.recent_runs("zeta", 1)), 1)
        self.assertEqual(len(self.store.history(limit=0)), 1)
        self.assertEqual(len(self.store.history(limit=100000)), 3)

    def test_reopen_database_keeps_state(self):
        check = self.make(failure_threshold=1)
        self.record(check, False, "2026-12-27T10:00:00Z")
        reopened = Store(self.db_path)
        summary = reopened.get_check_summary("demo-check")
        self.assertEqual(summary["status"], "down")
        self.assertEqual(reopened.count_pending_alerts(), 1)
        self.assertEqual(len(reopened.recent_runs("demo-check")), 1)
        self.assertEqual(len(reopened.list_alerts()), 1)


class StateMachineTests(StorageTestCase):
    def test_full_state_machine_and_single_alert_per_transition(self):
        check = self.make(failure_threshold=2, success_threshold=2)
        steps = [
            (True, "t01", "up", None, "pending", 0, 1),
            (False, "t02", "up", None, "up", 1, 0),
            (True, "t03", "up", None, "up", 0, 1),
            (False, "t04", "up", None, "up", 1, 0),
            (False, "t05", "down", "check.failed", "up", 2, 0),
            (False, "t06", "down", None, "down", 3, 0),
            (True, "t07", "down", None, "down", 0, 1),
            (False, "t08", "down", None, "down", 1, 0),
            (True, "t09", "down", None, "down", 0, 1),
            (True, "t10", "up", "check.resolved", "down", 0, 2),
            (True, "t11", "up", None, "up", 0, 3),
        ]
        for index, (ok, label, status, event, previous, failures, successes) in enumerate(steps, 1):
            when = f"2026-12-27T10:{index:02d}:00Z"
            transition = self.record(check, ok, when, error=None if ok else "boom")
            with self.subTest(step=label):
                self.assertEqual(transition["run_id"], index)
                self.assertEqual(transition["status"], status)
                self.assertEqual(transition["event"], event)
                self.assertEqual(transition["previous_status"], previous)
                self.assertEqual(transition["consecutive_failures"], failures)
                self.assertEqual(transition["consecutive_successes"], successes)
        alerts = self.store.list_alerts()
        self.assertEqual(len(alerts), 2)
        self.assertEqual({a["event"] for a in alerts}, {"check.failed", "check.resolved"})
        failed = next(a for a in alerts if a["event"] == "check.failed")
        resolved = next(a for a in alerts if a["event"] == "check.resolved")
        self.assertEqual(failed["created_at"], "2026-12-27T10:05:00Z")
        self.assertEqual(failed["payload"]["state"]["status"], "down")
        self.assertEqual(failed["payload"]["state"]["previous_status"], "up")
        self.assertEqual(failed["payload"]["run"]["id"], 5)
        self.assertEqual(failed["payload"]["run"]["failed_step"], "step")
        self.assertEqual(failed["payload"]["run"]["error"], "boom")
        self.assertEqual(failed["payload"]["steps"][0]["status_code"], 503)
        self.assertEqual(resolved["payload"]["state"]["status"], "up")
        self.assertEqual(resolved["payload"]["state"]["previous_status"], "down")
        self.assertEqual(resolved["payload"]["run"]["id"], 10)
        self.assertEqual(resolved["payload"]["event"], "check.resolved")
        self.assertEqual(self.store.count_pending_alerts(), 2)

    def test_first_failure_with_threshold_one_alerts_from_pending(self):
        check = self.make(failure_threshold=1)
        transition = self.record(check, False, "2026-12-27T10:00:00Z")
        self.assertEqual(transition["status"], "down")
        self.assertEqual(transition["event"], "check.failed")
        alert = transition["alert"]
        self.assertEqual(alert["event"], "check.failed")
        self.assertEqual(alert["status"], "pending")
        payload = self.store.list_alerts()[0]["payload"]
        self.assertEqual(payload["state"]["previous_status"], "pending")

    def test_pending_fail_below_threshold_then_pass_goes_up(self):
        check = self.make(failure_threshold=2)
        first = self.record(check, False, "2026-12-27T10:00:00Z")
        self.assertEqual(first["status"], "pending")
        self.assertIsNone(first["event"])
        self.assertEqual(first["consecutive_failures"], 1)
        second = self.record(check, True, "2026-12-27T10:01:00Z")
        self.assertEqual(second["status"], "up")
        self.assertIsNone(second["event"])
        self.assertEqual(second["consecutive_failures"], 0)
        self.assertEqual(self.store.count_pending_alerts(), 0)

    def test_status_since_changes_only_on_transition(self):
        check = self.make(failure_threshold=2, success_threshold=2)
        self.record(check, True, "2026-12-27T10:00:00Z")
        self.assertEqual(self.store.get_check_summary("demo-check")["status_since"], "2026-12-27T10:00:00Z")
        self.record(check, False, "2026-12-27T10:01:00Z")
        self.assertEqual(self.store.get_check_summary("demo-check")["status_since"], "2026-12-27T10:00:00Z")
        self.record(check, False, "2026-12-27T10:02:00Z")
        self.assertEqual(self.store.get_check_summary("demo-check")["status_since"], "2026-12-27T10:02:00Z")
        self.record(check, True, "2026-12-27T10:03:00Z")
        self.assertEqual(self.store.get_check_summary("demo-check")["status_since"], "2026-12-27T10:02:00Z")
        self.record(check, True, "2026-12-27T10:04:00Z")
        self.assertEqual(self.store.get_check_summary("demo-check")["status_since"], "2026-12-27T10:04:00Z")

    def test_recovery_threshold_one(self):
        check = self.make(failure_threshold=1, success_threshold=1)
        self.record(check, False, "2026-12-27T10:00:00Z")
        transition = self.record(check, True, "2026-12-27T10:01:00Z")
        self.assertEqual(transition["status"], "up")
        self.assertEqual(transition["event"], "check.resolved")
        self.assertEqual(transition["previous_status"], "down")

    def test_success_resets_failures_and_failure_resets_successes(self):
        check = self.make(failure_threshold=3, success_threshold=2)
        self.record(check, False, "2026-12-27T10:00:00Z")
        self.record(check, False, "2026-12-27T10:01:00Z")
        third = self.record(check, True, "2026-12-27T10:02:00Z")
        self.assertEqual(third["consecutive_failures"], 0)
        self.assertEqual(third["status"], "up")
        fourth = self.record(check, False, "2026-12-27T10:03:00Z")
        self.assertEqual(fourth["status"], "up")
        self.assertEqual(fourth["consecutive_failures"], 1)

    def test_alert_count_is_stable_while_down(self):
        check = self.make(failure_threshold=1)
        for minute in range(5):
            self.record(check, False, f"2026-12-27T10:0{minute}:00Z")
        self.assertEqual(len(self.store.list_alerts()), 1)
        self.assertEqual(self.store.count_pending_alerts(), 1)


class SummaryAndRetentionTests(StorageTestCase):
    def test_summary_window_uptime_and_averages(self):
        check = self.make(tags=["a", "b"])
        old_time = iso(-7200)
        recent_time = iso(-60)
        self.record(check, False, old_time, error="old failure")
        self.record(check, True, recent_time)
        one_hour = self.store.get_check_summary("demo-check", window_hours=1)
        self.assertEqual(one_hour["runs_in_window"], 1)
        self.assertEqual(one_hour["ok_runs_in_window"], 1)
        self.assertEqual(one_hour["uptime_pct"], 100.0)
        self.assertEqual(one_hour["avg_duration_ms"], 12.5)
        self.assertEqual(one_hour["window_hours"], 1.0)
        self.assertTrue(one_hour["last_ok"])
        self.assertIsNone(one_hour["last_error"])
        self.assertEqual(one_hour["tags"], ["a", "b"])
        three_hours = self.store.get_check_summary("demo-check", window_hours=3)
        self.assertEqual(three_hours["runs_in_window"], 2)
        self.assertEqual(three_hours["ok_runs_in_window"], 1)
        self.assertEqual(three_hours["uptime_pct"], 50.0)
        self.assertTrue(three_hours["last_ok"])
        self.assertIsNone(three_hours["last_error"])

    def test_summary_pending_alerts_count(self):
        check = self.make(failure_threshold=1)
        self.record(check, False, iso(-10))
        summary = self.store.get_check_summary("demo-check")
        self.assertEqual(summary["pending_alerts"], 1)
        alert_id = self.store.list_alerts()[0]["id"]
        self.store.record_alert_attempt(alert_id, True, None, now=iso())
        self.assertEqual(self.store.get_check_summary("demo-check")["pending_alerts"], 0)

    def test_alert_attempt_lifecycle(self):
        check = self.make(failure_threshold=1)
        self.record(check, False, "2026-12-27T10:00:00Z")
        alert = self.store.list_alerts()[0]
        alert_id = alert["id"]
        self.assertEqual(alert["status"], "pending")
        self.assertEqual(alert["attempts"], 0)
        pending = self.store.pending_alerts()
        self.assertEqual(len(pending), 1)
        self.assertIn("payload_json", pending[0])
        self.assertFalse(self.store.record_alert_attempt(alert_id, False, "webhook returned HTTP 500", now="2026-12-27T10:01:00Z"))
        row = self.store.list_alerts()[0]
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["last_error"], "webhook returned HTTP 500")
        self.assertIsNone(row["delivered_at"])
        self.store.record_alert_attempt(alert_id, False, "webhook returned HTTP 502", now="2026-12-27T10:02:00Z")
        self.assertEqual(self.store.list_alerts()[0]["attempts"], 2)
        self.assertTrue(self.store.record_alert_attempt(alert_id, True, None, now="2026-12-27T10:03:00Z"))
        row = self.store.list_alerts()[0]
        self.assertEqual(row["status"], "delivered")
        self.assertEqual(row["attempts"], 3)
        self.assertIsNone(row["last_error"])
        self.assertEqual(row["delivered_at"], "2026-12-27T10:03:00Z")
        self.assertEqual(self.store.pending_alerts(), [])
        self.assertFalse(self.store.record_alert_attempt(alert_id, True, None, now="2026-12-27T10:04:00Z"))
        self.assertEqual(self.store.list_alerts()[0]["attempts"], 3)
        self.assertFalse(self.store.record_alert_attempt(9999, True, None, now="2026-12-27T10:04:00Z"))

    def test_list_alerts_filter_and_limit(self):
        first = self.make(name="first", failure_threshold=1)
        second = self.make(name="second", failure_threshold=1)
        self.record(first, False, "2026-12-27T10:00:00Z")
        self.record(second, False, "2026-12-27T10:01:00Z")
        self.assertEqual(len(self.store.list_alerts()), 2)
        self.assertEqual([a["check"] for a in self.store.list_alerts("first")], ["first"])
        self.assertEqual(len(self.store.list_alerts(limit=1)), 1)
        self.assertEqual(len(self.store.list_alerts("missing")), 0)

    def test_prune_removes_old_runs_and_delivered_alerts_only(self):
        check = self.make(name="old-check", failure_threshold=1, success_threshold=1)
        old = iso(-10 * 86400)
        self.record(check, False, old, error="old failure")
        failed_alert = self.store.list_alerts()[0]
        self.store.record_alert_attempt(failed_alert["id"], True, None, now=old)
        self.record(check, True, iso(-10 * 86400 + 60))
        alerts = self.store.list_alerts()
        self.assertEqual({a["status"] for a in alerts}, {"delivered", "pending"})
        recent_check = self.make(name="recent-check", failure_threshold=1)
        self.record(recent_check, False, iso(-60))
        result = self.store.prune(retention_days=7, now=time.time())
        self.assertEqual(result["runs_deleted"], 2)
        self.assertEqual(result["alerts_deleted"], 1)
        self.assertEqual(len(self.store.recent_runs("old-check")), 0)
        self.assertEqual(len(self.store.recent_runs("recent-check")), 1)
        remaining = self.store.list_alerts()
        self.assertEqual(len(remaining), 2)  # old pending resolved alert + recent pending alert
        self.assertTrue(all(a["status"] == "pending" for a in remaining))
        self.assertEqual(self.store.count_pending_alerts(), 2)

    def test_prune_keeps_recent_delivered_alert(self):
        check = self.make(failure_threshold=1)
        self.record(check, False, iso(-60))
        alert_id = self.store.list_alerts()[0]["id"]
        self.store.record_alert_attempt(alert_id, True, None, now=iso())
        result = self.store.prune(retention_days=7, now=time.time())
        self.assertEqual(result["runs_deleted"], 0)
        self.assertEqual(result["alerts_deleted"], 0)
        self.assertEqual(len(self.store.list_alerts()), 1)


if __name__ == "__main__":
    unittest.main()
