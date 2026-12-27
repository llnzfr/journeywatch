"""SQLite (WAL) persistence: checks, runs, state machine and alert outbox."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .alerts import build_alert_payload
from .util import canonical_json, digest_json, utc_now_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS checks (
    name TEXT PRIMARY KEY,
    filename TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL,
    config_digest TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS check_state (
    check_name TEXT PRIMARY KEY REFERENCES checks(name) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'up', 'down')),
    status_since TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    consecutive_successes INTEGER NOT NULL DEFAULT 0,
    last_run_at TEXT,
    last_ok INTEGER,
    last_duration_ms REAL,
    last_error TEXT,
    last_failed_step TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    check_name TEXT NOT NULL REFERENCES checks(name) ON DELETE CASCADE,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    ok INTEGER NOT NULL,
    duration_ms REAL NOT NULL,
    failed_step TEXT,
    error TEXT,
    steps_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_check_id ON runs(check_name, id DESC);
CREATE INDEX IF NOT EXISTS idx_runs_started ON runs(started_at);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    check_name TEXT NOT NULL,
    run_id INTEGER,
    event TEXT NOT NULL CHECK (event IN ('check.failed', 'check.resolved')),
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'delivered', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    delivered_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alerts_status ON alerts(status, id);
CREATE INDEX IF NOT EXISTS idx_alerts_check ON alerts(check_name, id DESC);
"""


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    @contextmanager
    def _tx(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    @contextmanager
    def _read(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _init(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    # ----- checks ---------------------------------------------------------
    def _register_check_conn(self, conn: sqlite3.Connection, check: dict, filename: str, stamp: str) -> None:
        config_json = canonical_json(check)
        digest = digest_json(check)
        conn.execute(
            """INSERT INTO checks(name, filename, description, config_json, config_digest, registered_at, updated_at)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(name) DO UPDATE SET
                 filename=CASE WHEN excluded.filename <> '' THEN excluded.filename ELSE checks.filename END,
                 description=excluded.description,
                 config_json=excluded.config_json,
                 config_digest=excluded.config_digest,
                 updated_at=excluded.updated_at""",
            (check["name"], filename, check.get("description", ""), config_json, digest, stamp, stamp),
        )
        conn.execute(
            """INSERT OR IGNORE INTO check_state(check_name, status, status_since, consecutive_failures,
                   consecutive_successes, updated_at) VALUES(?, 'pending', ?, 0, 0, ?)""",
            (check["name"], stamp, stamp),
        )

    def register_check(self, check: dict, filename: str = "", now=None) -> None:
        stamp = utc_now_iso(now)
        with self._tx() as conn:
            self._register_check_conn(conn, check, filename, stamp)

    # ----- runs and state machine -----------------------------------------
    def record_run(self, check: dict, result: dict, now=None) -> dict:
        """Persist a run, apply thresholds and enqueue at most one alert per transition."""
        stamp = utc_now_iso(now) if now is not None else result["finished_at"]
        with self._tx() as conn:
            self._register_check_conn(conn, check, "", stamp)
            cur = conn.execute(
                """INSERT INTO runs(check_name, started_at, finished_at, ok, duration_ms, failed_step, error, steps_json, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    check["name"], result["started_at"], result["finished_at"], 1 if result["ok"] else 0,
                    float(result["duration_ms"]), result["failed_step"], result["error"],
                    canonical_json(result["steps"]), stamp,
                ),
            )
            run_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM check_state WHERE check_name = ?", (check["name"],)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO check_state(check_name, status, status_since, consecutive_failures, consecutive_successes, updated_at) VALUES(?, 'pending', ?, 0, 0, ?)",
                    (check["name"], stamp, stamp),
                )
                row = conn.execute("SELECT * FROM check_state WHERE check_name = ?", (check["name"],)).fetchone()
            previous_status = row["status"]
            failures = int(row["consecutive_failures"])
            successes = int(row["consecutive_successes"])
            status_since = row["status_since"] or stamp
            event = None
            if result["ok"]:
                failures = 0
                successes += 1
                if previous_status == "down":
                    if successes >= int(check["success_threshold"]):
                        status = "up"
                        event = "check.resolved"
                    else:
                        status = "down"
                else:
                    status = "up"
            else:
                successes = 0
                failures += 1
                if previous_status == "down":
                    status = "down"
                elif failures >= int(check["failure_threshold"]):
                    status = "down"
                    event = "check.failed"
                else:
                    status = previous_status
            if status != previous_status:
                status_since = stamp
            state = {
                "status": status,
                "status_since": status_since,
                "consecutive_failures": failures,
                "consecutive_successes": successes,
                "event": event,
            }
            conn.execute(
                """UPDATE check_state SET status=?, status_since=?, consecutive_failures=?, consecutive_successes=?,
                       last_run_at=?, last_ok=?, last_duration_ms=?, last_error=?, last_failed_step=?, updated_at=?
                   WHERE check_name=?""",
                (
                    status, status_since, failures, successes, result["finished_at"], 1 if result["ok"] else 0,
                    float(result["duration_ms"]), result["error"], result["failed_step"], stamp, check["name"],
                ),
            )
            alert = None
            if event is not None:
                payload = build_alert_payload(
                    check, result, run_id=run_id, previous_status=previous_status, state=state
                )
                payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                alert_cur = conn.execute(
                    """INSERT INTO alerts(check_name, run_id, event, created_at, payload_json, status, attempts, updated_at)
                       VALUES(?,?,?,?,?, 'pending', 0, ?)""",
                    (check["name"], run_id, event, result["finished_at"], payload_json, stamp),
                )
                alert = {
                    "id": int(alert_cur.lastrowid),
                    "check_name": check["name"],
                    "run_id": run_id,
                    "event": event,
                    "created_at": result["finished_at"],
                    "status": "pending",
                }
        return {
            "run_id": run_id,
            "previous_status": previous_status,
            "status": status,
            "event": event,
            "alert": alert,
            "consecutive_failures": failures,
            "consecutive_successes": successes,
            "status_since": status_since,
        }

    def _run_row_to_dict(self, row: sqlite3.Row) -> dict:
        try:
            steps = json.loads(row["steps_json"])
        except (json.JSONDecodeError, TypeError):
            steps = []
        return {
            "id": row["id"],
            "check": row["check_name"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "ok": bool(row["ok"]),
            "duration_ms": row["duration_ms"],
            "failed_step": row["failed_step"],
            "error": row["error"],
            "steps": steps,
        }

    def recent_runs(self, check_name: str, limit: int = 50) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE check_name = ? ORDER BY id DESC LIMIT ?", (check_name, limit)
            ).fetchall()
        return [self._run_row_to_dict(row) for row in rows]

    def history(self, check_name: str | None = None, limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        with self._read() as conn:
            if check_name:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE check_name = ? ORDER BY id DESC LIMIT ?", (check_name, limit)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._run_row_to_dict(row) for row in rows]

    def get_run(self, run_id: int) -> dict | None:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (int(run_id),)).fetchone()
        return self._run_row_to_dict(row) if row else None

    # ----- summaries ------------------------------------------------------
    def check_summaries(self, window_hours: float = 24.0) -> list[dict]:
        window_hours = float(window_hours)
        cutoff = utc_now_iso(time.time() - window_hours * 3600.0)
        with self._read() as conn:
            rows = conn.execute(
                """SELECT c.name, c.filename, c.description, c.config_json, c.config_digest, c.updated_at AS config_updated_at,
                          s.status, s.status_since, s.consecutive_failures, s.consecutive_successes,
                          s.last_run_at, s.last_ok, s.last_duration_ms, s.last_error, s.last_failed_step
                   FROM checks c JOIN check_state s ON s.check_name = c.name
                   ORDER BY c.name"""
            ).fetchall()
            out: list[dict] = []
            for row in rows:
                try:
                    config = json.loads(row["config_json"])
                except (json.JSONDecodeError, TypeError):
                    config = {}
                agg = conn.execute(
                    """SELECT COUNT(*) AS total, COALESCE(SUM(ok), 0) AS ok_count, AVG(duration_ms) AS avg_duration
                       FROM runs WHERE check_name = ? AND started_at >= ?""",
                    (row["name"], cutoff),
                ).fetchone()
                pending = conn.execute(
                    "SELECT COUNT(*) FROM alerts WHERE check_name = ? AND status = 'pending'", (row["name"],)
                ).fetchone()[0]
                total = int(agg["total"])
                ok_count = int(agg["ok_count"])
                out.append({
                    "name": row["name"],
                    "filename": row["filename"],
                    "description": row["description"],
                    "tags": list(config.get("tags", [])),
                    "interval_seconds": config.get("interval_seconds"),
                    "timeout_seconds": config.get("timeout_seconds"),
                    "failure_threshold": config.get("failure_threshold"),
                    "success_threshold": config.get("success_threshold"),
                    "config_digest": row["config_digest"],
                    "config_updated_at": row["config_updated_at"],
                    "status": row["status"],
                    "status_since": row["status_since"],
                    "consecutive_failures": row["consecutive_failures"],
                    "consecutive_successes": row["consecutive_successes"],
                    "last_run_at": row["last_run_at"],
                    "last_ok": None if row["last_ok"] is None else bool(row["last_ok"]),
                    "last_duration_ms": row["last_duration_ms"],
                    "last_error": row["last_error"],
                    "last_failed_step": row["last_failed_step"],
                    "window_hours": window_hours,
                    "runs_in_window": total,
                    "ok_runs_in_window": ok_count,
                    "uptime_pct": round(100.0 * ok_count / total, 2) if total else None,
                    "avg_duration_ms": round(float(agg["avg_duration"]), 1) if agg["avg_duration"] is not None else None,
                    "pending_alerts": int(pending),
                })
        return out

    def get_check_summary(self, name: str, window_hours: float = 24.0) -> dict | None:
        for item in self.check_summaries(window_hours=window_hours):
            if item["name"] == name:
                return item
        return None

    def list_checks(self) -> list[str]:
        with self._read() as conn:
            rows = conn.execute("SELECT name FROM checks ORDER BY name").fetchall()
        return [row["name"] for row in rows]

    # ----- alerts ---------------------------------------------------------
    def _alert_row_to_dict(self, row: sqlite3.Row, *, parse_payload: bool = True) -> dict:
        payload = None
        if parse_payload:
            try:
                payload = json.loads(row["payload_json"])
            except (json.JSONDecodeError, TypeError):
                payload = None
        return {
            "id": row["id"],
            "check": row["check_name"],
            "run_id": row["run_id"],
            "event": row["event"],
            "created_at": row["created_at"],
            "status": row["status"],
            "attempts": row["attempts"],
            "last_error": row["last_error"],
            "delivered_at": row["delivered_at"],
            "payload": payload,
        }

    def pending_alerts(self) -> list[dict]:
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM alerts WHERE status = 'pending' ORDER BY id ASC").fetchall()
        out = []
        for row in rows:
            item = self._alert_row_to_dict(row, parse_payload=False)
            item["payload_json"] = row["payload_json"]
            out.append(item)
        return out

    def list_alerts(self, check_name: str | None = None, limit: int = 50) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        with self._read() as conn:
            if check_name:
                rows = conn.execute(
                    "SELECT * FROM alerts WHERE check_name = ? ORDER BY id DESC LIMIT ?", (check_name, limit)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._alert_row_to_dict(row) for row in rows]

    def record_alert_attempt(self, alert_id: int, delivered: bool, error: str | None, now=None) -> bool:
        stamp = utc_now_iso(now)
        message = None if delivered else (str(error or "delivery failed")[:300])
        with self._tx() as conn:
            row = conn.execute("SELECT status FROM alerts WHERE id = ?", (int(alert_id),)).fetchone()
            if row is None or row["status"] != "pending":
                return False
            if delivered:
                conn.execute(
                    "UPDATE alerts SET status='delivered', attempts=attempts+1, last_error=NULL, delivered_at=?, updated_at=? WHERE id=?",
                    (stamp, stamp, int(alert_id)),
                )
            else:
                conn.execute(
                    "UPDATE alerts SET attempts=attempts+1, last_error=?, updated_at=? WHERE id=?",
                    (message, stamp, int(alert_id)),
                )
        return bool(delivered)

    def count_pending_alerts(self) -> int:
        with self._read() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM alerts WHERE status = 'pending'").fetchone()[0])

    # ----- retention ------------------------------------------------------
    def prune(self, retention_days: int, now=None) -> dict:
        cutoff = utc_now_iso(time.time() - int(retention_days) * 86400) if now is None else utc_now_iso(now - int(retention_days) * 86400)
        with self._tx() as conn:
            runs_deleted = conn.execute("DELETE FROM runs WHERE started_at < ?", (cutoff,)).rowcount
            alerts_deleted = conn.execute(
                "DELETE FROM alerts WHERE created_at < ? AND status = 'delivered'", (cutoff,)
            ).rowcount
        return {"cutoff": cutoff, "runs_deleted": int(runs_deleted), "alerts_deleted": int(alerts_deleted)}
