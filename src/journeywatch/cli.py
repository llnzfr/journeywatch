"""Command-line interface for journeywatch."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import WATERMARK, __version__
from .alerts import dispatch_pending
from .check import CheckError, load_check_dir, load_check_file
from .config import ConfigError, build_environ, load_config
from .engine import execute_journey
from .storage import Store
from .util import digest_json


def _print_json(payload) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False))


def _load_input(path_str: str):
    """Return (checks, files, errors) or raise FileNotFoundError/NotADirectoryError."""
    path = Path(path_str)
    if not path.exists():
        raise FileNotFoundError(f"checks path not found: {path}")
    if path.is_dir():
        result = load_check_dir(path)
        return result["checks"], result["files"], result["errors"]
    errors = []
    try:
        check = load_check_file(path)
    except CheckError as exc:
        return [], {}, [{"file": path.name, "error": str(exc)}]
    return [check], {check["name"]: str(path)}, errors


def _resolve_db(args) -> str:
    if getattr(args, "db", None):
        return args.db
    if getattr(args, "config", None):
        try:
            return load_config(args.config)["database"]
        except ConfigError:
            raise
    return "journeywatch.db"


def _require_db(path: str) -> None:
    if not Path(path).exists():
        raise FileNotFoundError(f"database not found: {path} (run a check or `journeywatch run` first)")


def _load_runtime_config(args, *, db_override: bool = True) -> dict:
    config = load_config(getattr(args, "config", None))
    if db_override and getattr(args, "db", None):
        config["database"] = args.db
    return config


# ----- commands -----------------------------------------------------------
def cmd_validate(args) -> int:
    checks, files, errors = _load_input(args.path)
    if args.json:
        _print_json({
            "ok": not errors and bool(checks),
            "valid": [{"name": c["name"], "file": Path(files.get(c["name"], "")).name, "steps": len(c["steps"]), "digest": digest_json(c)} for c in checks],
            "errors": errors,
        })
    else:
        for check in checks:
            print(f"OK   {check['name']}  ({Path(files.get(check['name'], '')).name}, {len(check['steps'])} steps)")
        for err in errors:
            print(f"FAIL {err['file']}: {err['error']}", file=sys.stderr)
        print(f"{len(checks)} valid, {len(errors)} invalid")
    if errors or not checks:
        if not errors and not checks:
            print("no check files found", file=sys.stderr)
        return 1
    return 0


def cmd_test(args) -> int:
    checks, files, errors = _load_input(args.path)
    try:
        environ = build_environ(args.env_file)
    except ConfigError as exc:
        print(f"journeywatch: {exc}", file=sys.stderr)
        return 2
    results = []
    for check in checks:
        result = execute_journey(check, environ)
        results.append({"file": Path(files.get(check["name"], "")).name, "result": result})
    ok = not errors and bool(results) and all(item["result"]["ok"] for item in results)
    if args.json:
        _print_json({"ok": ok, "results": results, "errors": errors})
    else:
        for item in results:
            result = item["result"]
            if result["ok"]:
                print(f"PASS {result['check']}  {result['duration_ms']}ms  {len(result['steps'])} steps")
            else:
                print(f"FAIL {result['check']}  {result['duration_ms']}ms  step={result['failed_step']}  error={result['error']}")
            for step in result["steps"]:
                if step["skipped"]:
                    print(f"     skip {step['id']} ({step['method']})")
                elif not step["ok"]:
                    print(f"     fail {step['id']} ({step['method']}) status={step['status_code']} error={step['error']}")
                else:
                    print(f"     ok   {step['id']} ({step['method']}) status={step['status_code']} {step['duration_ms']}ms")
        for err in errors:
            print(f"FAIL {err['file']}: {err['error']}", file=sys.stderr)
        print("all checks passed" if ok else "one or more checks failed")
    if not results and not errors:
        print("no check files found", file=sys.stderr)
        return 1
    return 0 if ok else 1


def cmd_run(args) -> int:
    try:
        config = _load_runtime_config(args)
        environ = build_environ(args.env_file)
        checks, files, errors = _load_input(args.path)
    except (ConfigError, FileNotFoundError, NotADirectoryError) as exc:
        print(f"journeywatch: {exc}", file=sys.stderr)
        return 2
    if errors or not checks:
        if args.json:
            _print_json({"ok": False, "checks": [], "deliveries": [], "errors": errors or [{"file": "", "error": "no check files found"}]})
        else:
            for err in errors:
                print(f"FAIL {err['file']}: {err['error']}", file=sys.stderr)
            if not errors:
                print("journeywatch: no check files found", file=sys.stderr)
        return 1
    try:
        store = Store(config["database"])
    except Exception as exc:
        print(f"journeywatch: cannot open database: {exc}", file=sys.stderr)
        return 2
    entries = []
    for check in checks:
        result = execute_journey(check, environ)
        transition = store.record_run(check, result)
        entries.append({
            "name": check["name"],
            "ok": result["ok"],
            "run_id": transition["run_id"],
            "status": transition["status"],
            "previous_status": transition["previous_status"],
            "event": transition["event"],
            "alert": transition["alert"],
            "failed_step": result["failed_step"],
            "error": result["error"],
            "duration_ms": result["duration_ms"],
            "steps": result["steps"],
        })
    deliveries: list[dict] = []
    if config.get("webhook"):
        # Even when all checks pass, retry earlier pending alerts.
        deliveries = dispatch_pending(store, config["webhook"], environ)
    overall = all(entry["ok"] for entry in entries)
    if args.json:
        _print_json({"ok": overall, "checks": entries, "deliveries": deliveries, "errors": errors})
    else:
        for entry in entries:
            word = "PASS" if entry["ok"] else "FAIL"
            event = f" event={entry['event']}" if entry["event"] else ""
            print(f"{word} {entry['name']}  state={entry['status']}{event}  run#{entry['run_id']}  {entry['duration_ms']}ms")
            if not entry["ok"]:
                print(f"     step={entry['failed_step']} error={entry['error']}")
            if entry["alert"]:
                print(f"     alert #{entry['alert']['id']} {entry['alert']['event']} queued ({entry['alert']['status']})")
        for delivery in deliveries:
            if delivery["delivered"]:
                print(f"webhook alert #{delivery['id']} {delivery['event']} delivered")
            else:
                print(f"webhook alert #{delivery['id']} {delivery['event']} pending: {delivery['error']}")
        print("all checks passed" if overall else "one or more checks failed")
    return 0 if overall else 1


def _summary_line(item: dict) -> str:
    uptime = "n/a" if item["uptime_pct"] is None else f"{item['uptime_pct']:.1f}%"
    last = item["last_run_at"] or "never"
    status = item["status"].upper()
    line = f"{item['name']:<20} {status:<7} uptime={uptime:<6} runs={item['runs_in_window']:<4} last={last}"
    if item["last_error"]:
        line += f"  error_step={item['last_failed_step']} error={item['last_error']}"
    return line


def cmd_status(args) -> int:
    try:
        db_path = _resolve_db(args)
        _require_db(db_path)
        store = Store(db_path)
    except (ConfigError, FileNotFoundError, OSError) as exc:
        print(f"journeywatch: {exc}", file=sys.stderr)
        return 2
    if args.check:
        summary = store.get_check_summary(args.check)
        if summary is None:
            print(f"journeywatch: unknown check: {args.check}", file=sys.stderr)
            return 2
        last_run = store.recent_runs(args.check, 1)
        if args.json:
            _print_json({"check": summary, "last_run": last_run[0] if last_run else None})
        else:
            print(_summary_line(summary))
            print(f"tags={','.join(summary['tags']) or '-'} threshold_fail={summary['failure_threshold']} threshold_ok={summary['success_threshold']}")
            if last_run:
                run = last_run[0]
                for step in run["steps"]:
                    mark = "skip" if step["skipped"] else ("ok" if step["ok"] else "fail")
                    print(f"  {mark:<4} {step['id']:<16} {step['method']:<6} status={step['status_code']} {step['duration_ms']}ms")
        return 0
    summaries = store.check_summaries()
    if args.json:
        _print_json({"checks": summaries})
    else:
        if not summaries:
            print("no checks registered")
            return 0
        for item in summaries:
            print(_summary_line(item))
    return 0


def cmd_history(args) -> int:
    try:
        db_path = _resolve_db(args)
        _require_db(db_path)
        store = Store(db_path)
    except (ConfigError, FileNotFoundError, OSError) as exc:
        print(f"journeywatch: {exc}", file=sys.stderr)
        return 2
    if args.check not in store.list_checks():
        print(f"journeywatch: unknown check: {args.check}", file=sys.stderr)
        return 2
    runs = store.recent_runs(args.check, args.limit)
    if args.json:
        _print_json({"check": args.check, "runs": runs})
    else:
        if not runs:
            print("no runs recorded")
            return 0
        for run in runs:
            word = "PASS" if run["ok"] else "FAIL"
            extra = f" step={run['failed_step']} error={run['error']}" if not run["ok"] else ""
            print(f"#{run['id']:<5} {run['finished_at']}  {word}  {run['duration_ms']}ms{extra}")
            for step in run["steps"]:
                mark = "skip" if step["skipped"] else ("ok" if step["ok"] else "fail")
                print(f"       {mark:<4} {step['id']:<16} {step['method']:<6} status={step['status_code']} {step['duration_ms']}ms" + (f" error={step['error']}" if step["error"] else ""))
    return 0


def cmd_alerts(args) -> int:
    try:
        db_path = _resolve_db(args)
        _require_db(db_path)
        store = Store(db_path)
    except (ConfigError, FileNotFoundError, OSError) as exc:
        print(f"journeywatch: {exc}", file=sys.stderr)
        return 2
    if args.check and args.check not in store.list_checks():
        print(f"journeywatch: unknown check: {args.check}", file=sys.stderr)
        return 2
    alerts = store.list_alerts(args.check, args.limit)
    if args.json:
        _print_json({"alerts": alerts})
    else:
        if not alerts:
            print("no alerts recorded")
            return 0
        for alert in alerts:
            tail = f" error={alert['last_error']}" if alert["last_error"] else ""
            delivered = f" delivered={alert['delivered_at']}" if alert["delivered_at"] else ""
            print(f"#{alert['id']:<5} {alert['event']:<15} {alert['check']:<20} {alert['status']:<9} attempts={alert['attempts']} created={alert['created_at']}{delivered}{tail}")
    return 0


def cmd_serve(args) -> int:
    from .dashboard import create_server
    from .scheduler import Scheduler

    try:
        config = load_config(args.config)
        if args.db:
            config["database"] = args.db
        if args.host:
            config["host"] = args.host
        if args.port is not None:
            config["port"] = args.port
        environ = build_environ(args.env_file)
        checks_dir = Path(args.checks_dir)
        if not checks_dir.exists() or not checks_dir.is_dir():
            print(f"journeywatch: checks directory not found: {checks_dir}", file=sys.stderr)
            return 2
        store = Store(config["database"])
    except (ConfigError, OSError) as exc:
        print(f"journeywatch: {exc}", file=sys.stderr)
        return 2

    def log(message: str) -> None:
        print(f"[journeywatch] {message}", file=sys.stderr, flush=True)

    scheduler = None
    if not args.no_scheduler:
        scheduler = Scheduler(args.checks_dir, store, config, environ=environ, logger=log)
        try:
            scheduler.start()
        except OSError as exc:
            print(f"journeywatch: {exc}", file=sys.stderr)
            scheduler.stop()
            return 2
    else:
        try:
            loaded = load_check_dir(checks_dir)
        except OSError as exc:
            print(f"journeywatch: {exc}", file=sys.stderr)
            return 2
        for check in loaded["checks"]:
            store.register_check(check, loaded["files"].get(check["name"], ""))
        for err in loaded["errors"]:
            log(f"check skipped {err['file']}: {err['error']}")

    try:
        server = create_server(store, scheduler, host=config["host"], port=config["port"])
    except OSError as exc:
        print(f"journeywatch: cannot bind dashboard on {config['host']}:{config['port']}: {exc}", file=sys.stderr)
        if scheduler is not None:
            scheduler.stop()
        return 2
    actual_host, actual_port = server.server_address[0], server.server_address[1]
    print(f"journeywatch dashboard: http://{actual_host}:{actual_port}/", flush=True)
    print(f"database: {config['database']}", flush=True)
    print("scheduler: " + ("running" if scheduler is not None else "disabled (--no-scheduler)"), flush=True)
    print("press Ctrl+C to stop", flush=True)
    for err in (scheduler.reload_errors if scheduler is not None else []):
        log(f"check skipped {err['file'] or 'directory'}: {err['error']}")
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\njourneywatch: stopping", file=sys.stderr)
    finally:
        server.shutdown()
        server.server_close()
        if scheduler is not None:
            scheduler.stop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="journeywatch",
        description="Local-first synthetic monitoring for multi-step HTTP journeys.",
    )
    parser.add_argument("--version", action="version", version=f"journeywatch {__version__} ({WATERMARK})")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("validate", help="validate check files (YAML/JSON) without network access")
    p.add_argument("path", help="check file or directory")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("test", help="run checks once without writing a database or sending alerts")
    p.add_argument("path", help="check file or directory")
    p.add_argument("--env-file", help="local KEY=VALUE file with secrets (process environment wins)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_test)

    p = sub.add_parser("run", help="run checks once, persist runs/transitions and deliver pending alerts")
    p.add_argument("path", help="check file or directory")
    p.add_argument("--db", help="SQLite database path (overrides config)")
    p.add_argument("--config", help="JSON config file")
    p.add_argument("--env-file", help="local KEY=VALUE file with secrets")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("status", help="show state and 24h uptime from the database")
    p.add_argument("check", nargs="?", help="check name (all checks when omitted)")
    p.add_argument("--db", help="SQLite database path")
    p.add_argument("--config", help="JSON config file")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("history", help="show run history for a check")
    p.add_argument("check", help="check name")
    p.add_argument("--db", help="SQLite database path")
    p.add_argument("--config", help="JSON config file")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("alerts", help="show alert outbox entries")
    p.add_argument("check", nargs="?", help="filter by check name")
    p.add_argument("--db", help="SQLite database path")
    p.add_argument("--config", help="JSON config file")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_alerts)

    p = sub.add_parser("serve", help="start scheduler + read-only local dashboard")
    p.add_argument("checks_dir", help="directory with check YAML/JSON files")
    p.add_argument("--config", help="JSON config file")
    p.add_argument("--db", help="SQLite database path (overrides config)")
    p.add_argument("--host", help="bind host (default from config: 127.0.0.1)")
    p.add_argument("--port", type=int, help="bind port (default from config: 8765)")
    p.add_argument("--env-file", help="local KEY=VALUE file with secrets")
    p.add_argument("--no-scheduler", action="store_true", help="serve the dashboard without running checks")
    p.set_defaults(func=cmd_serve)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ConfigError, CheckError, FileNotFoundError, NotADirectoryError, OSError) as exc:
        print(f"journeywatch: {exc}", file=sys.stderr)
        return 2
