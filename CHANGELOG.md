# Changelog

All notable changes to `journeywatch` are documented here. Format based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [1.0.0] - 2026-12-27

First public release.

### Added
- Declarative HTTP journey checks as YAML or JSON (`version: 1`): ordered steps, methods, URL/query/header/JSON/body templates, `always_run` cleanup steps, strict schema validation with unknown-field rejection.
- Template expansion with `{{variable}}`, `${ENV}` and `${ENV:-default}`; chained extraction from JSONPath, response headers, regex groups, status code and body; JSONPath subset (`$`, `.key`, `['key']`, `[index]`) with no wildcards or filters.
- Assertions: allowed status list, `max_duration_ms`, `body_contains`, `body_regex` and JSONPath rules (`exists`, `equals`, `not_equals`, `type`).
- Local scheduler with immediate first run, jitter, per-check overlap protection, worker pool, periodic check reload and retention pruning.
- SQLite (WAL) history with a `pending → up/down` state machine, `failure_threshold` / `success_threshold`, and at most one alert per state transition (`check.failed`, `check.resolved`).
- Durable alert outbox with retries, deterministic JSON payloads and HMAC-SHA256 webhook signatures (`sha256=HMAC(secret, "<timestamp>.<body>")`).
- Read-only loopback dashboard (`/`, `/api/status`, `/api/history`, `/api/alerts`, `/api/health`) with strict CSP, no external assets and auto-refresh.
- CLI: `validate`, `test`, `run`, `status`, `history`, `alerts`, `serve`, plus `--version` and JSON output modes.
- Stateful demo API and two example journeys (`examples/`), local `.env` file support, MIT license, banner, 7-item roadmap.
- Automated tests (standard library `unittest`) and GitHub Actions CI on Ubuntu 3.11–3.14 and Windows 3.12.

### Security notes
- Secrets stay in environment variables; resolved URLs, request bodies, response bodies and extracted values are never stored in SQLite or returned by the dashboard.
- Error messages are sanitized by replacing known secret/extracted values and capped in length.
- The dashboard is read-only (`GET` only) and binds to `127.0.0.1` by default.
