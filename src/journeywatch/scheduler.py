"""Local scheduler: immediate first run, jitter, concurrency, reload and alert dispatch."""

from __future__ import annotations

import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .alerts import dispatch_pending
from .check import load_check_dir
from .engine import execute_journey


class Scheduler:
    def __init__(self, checks_dir, store, config: dict, *, environ: dict[str, str] | None = None, logger=None, rng=None):
        self.checks_dir = str(checks_dir)
        self.store = store
        self.config = config
        self.environ = dict(os.environ if environ is None else environ)
        self.logger = logger or (lambda message: None)
        self._rng = rng if rng is not None else random.Random()
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._alert_lock = threading.Lock()
        self._checks: dict[str, dict] = {}
        self._files: dict[str, str] = {}
        self._next_due: dict[str, float] = {}
        self._in_flight: set[str] = set()
        self._futures: list = []
        self._reload_errors: list[dict] = []
        self._loaded_once = False
        self._last_reload: float | None = None
        self._last_prune: float | None = None
        self._thread: threading.Thread | None = None
        self._executor = ThreadPoolExecutor(
            max_workers=int(config.get("max_workers", 4)), thread_name_prefix="journeywatch"
        )
        self._closed = False

    # ----- lifecycle ------------------------------------------------------
    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _reload_locked(self, now: float):
        result = load_check_dir(self.checks_dir)
        active: dict[str, dict] = {}
        for check in result["checks"]:
            name = check["name"]
            self.store.register_check(check, result["files"].get(name, ""))
            active[name] = check
            if name not in self._next_due:
                # First run of a newly discovered check happens on the next tick.
                self._next_due[name] = now
        for name in list(self._next_due):
            if name not in active:
                self._next_due.pop(name, None)
        self._checks = active
        self._files = dict(result["files"])
        self._reload_errors = list(result["errors"])
        self._last_reload = now
        self._loaded_once = True
        for err in self._reload_errors:
            self.logger(f"check reload skipped {err['file'] or 'directory'}: {err['error']}")
        return result

    def reload(self):
        with self._lock:
            return self._reload_locked(time.monotonic())

    def start(self) -> "Scheduler":
        with self._lock:
            if self._closed:
                raise RuntimeError("scheduler is closed")
            if self.is_running:
                return self
            if not self._loaded_once:
                self._reload_locked(time.monotonic())
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="journeywatch-scheduler", daemon=True)
            self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        if not self._closed:
            self._closed = True
            self._executor.shutdown(wait=True, cancel_futures=True)
        self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # keep the scheduler alive on unexpected errors
                self.logger(f"scheduler tick error ({type(exc).__name__})")
            self._stop.wait(0.05)

    # ----- scheduling -----------------------------------------------------
    def _next_delay(self, interval: float) -> float:
        jitter = float(self.config.get("jitter_fraction", 0.0))
        return float(interval) * (1.0 + jitter * self._rng.random())

    def tick(self, now_mono: float | None = None) -> list[str]:
        submitted: list[str] = []
        with self._lock:
            now = time.monotonic() if now_mono is None else float(now_mono)
            reload_seconds = float(self.config.get("reload_seconds", 5.0))
            if not self._loaded_once or self._last_reload is None or now - self._last_reload >= reload_seconds:
                try:
                    self._reload_locked(now)
                except OSError:
                    self._reload_errors = [{"file": "", "error": "checks directory is unavailable"}]
                    self._last_reload = now
                    self.logger("check reload failed: checks directory is unavailable")
            prune_interval = 3600.0
            if self._last_prune is None or now - self._last_prune >= prune_interval:
                try:
                    self.store.prune(int(self.config.get("retention_days", 30)))
                except Exception as exc:
                    self.logger(f"retention prune failed ({type(exc).__name__})")
                self._last_prune = now
            if self._stop.is_set() or self._closed:
                return submitted
            for name, check in list(self._checks.items()):
                due = self._next_due.get(name)
                if due is None or due > now or name in self._in_flight:
                    continue
                self._in_flight.add(name)
                # Provisional next due guards against a second submit before the callback runs.
                self._next_due[name] = now + float(check["interval_seconds"])
                future = self._executor.submit(self._run_check, check)
                self._futures.append(future)
                future.add_done_callback(lambda fut, check_name=name: self._on_done(check_name, fut))
                submitted.append(name)
        return submitted

    def _on_done(self, name: str, future) -> None:
        try:
            future.result()
        except Exception as exc:
            # Worker exceptions are already logged with type only; never log raw payloads here.
            self.logger(f"check {name}: worker ended with {type(exc).__name__}")
        with self._lock:
            self._in_flight.discard(name)
            check = self._checks.get(name)
            if check is None or self._closed:
                self._next_due.pop(name, None)
            else:
                self._next_due[name] = time.monotonic() + self._next_delay(float(check["interval_seconds"]))
            self._futures = [fut for fut in self._futures if fut is not future]

    def _run_check(self, check: dict) -> dict:
        try:
            result = execute_journey(check, self.environ)
        except Exception as exc:
            self.logger(f"check {check['name']}: execution error ({type(exc).__name__})")
            raise
        transition = self.store.record_run(check, result)
        deliveries: list[dict] = []
        if self.config.get("webhook"):
            with self._alert_lock:
                try:
                    deliveries = dispatch_pending(self.store, self.config.get("webhook"), self.environ)
                except Exception as exc:
                    self.logger(f"alert dispatch error ({type(exc).__name__})")
        status_text = "ok" if result["ok"] else "failed"
        event_text = f" event={transition['event']}" if transition.get("event") else ""
        self.logger(
            f"check {check['name']}: {status_text} state={transition['status']}{event_text} duration_ms={result['duration_ms']}"
        )
        return {"result": result, "transition": transition, "deliveries": deliveries}

    # ----- introspection --------------------------------------------------
    def snapshot(self) -> dict:
        with self._lock:
            now = time.monotonic()
            checks = []
            for name, check in sorted(self._checks.items()):
                due = self._next_due.get(name)
                checks.append({
                    "name": name,
                    "interval_seconds": check["interval_seconds"],
                    "next_due_seconds": round(max(0.0, (due if due is not None else now) - now), 2),
                    "in_flight": name in self._in_flight,
                })
            return {
                "running": self.is_running,
                "loaded": self._loaded_once,
                "checks": checks,
                "reload_errors": list(self._reload_errors),
            }

    @property
    def reload_errors(self) -> list[dict]:
        with self._lock:
            return list(self._reload_errors)

    def loaded_checks(self) -> list[dict]:
        with self._lock:
            return [self._checks[name] for name in sorted(self._checks)]
