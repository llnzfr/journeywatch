# journeywatch

![journeywatch banner](assets/banner.svg)

**Local-first synthetic monitoring for multi-step HTTP journeys.** Describe a real user journey as a YAML or JSON check. `journeywatch` runs the steps in order, extracts values from responses, chains them into later requests, stores history in SQLite, shows a read-only local dashboard, and sends HMAC-signed webhook alerts when a journey crosses its failure or recovery threshold.

- Python 3.11+ · runtime uses only the standard library
- Version **1.0.0** · MIT license · `llnzfr`
- 233 automated tests · CI on Ubuntu (Python 3.11–3.14) and Windows (Python 3.12)
- Repository: <https://github.com/llnzfr/journeywatch>

---

## Why this exists

Small teams often monitor one URL with a ping tool, then discover that the feature they actually care about is a **journey**: log in, create an order, read it back, delete it. Most tools make you choose between a hosted stack, a custom script in JavaScript, slow polling, or a single-request monitor.

Research for this project ran on **2026-12-27 from 16:37:07 UTC to 17:11:15 UTC (34 min 08 s)**. Sources reviewed:

| Source | What it told us |
| --- | --- |
| [Uptime Kuma issue #7291](https://github.com/louislam/uptime-kuma/issues/7291) (17 Apr 2026) | Community demand goes beyond a single request per monitor; chained steps are awkward in a single-URL model. |
| [Gatus suites documentation](https://gatus.io/docs/suites) | Suites are marked **alpha**, use a minimum interval of **10 minutes**, and have limits for multi-step flows. |
| [Gatus v5.38.0 README](https://github.com/TwiN/gatus/blob/v5.38.0/README.md) | Default storage is **memory**; history needs extra storage configuration. |
| [OneUptime custom-code monitor](https://oneuptime.com/docs/en/monitor/custom-code-monitor) | Custom code monitors have a **5-minute** minimum interval and depend on Postgres + ClickHouse + Valkey. |
| [Grafana synthetic monitoring setup](https://grafana.com/docs/grafana-cloud/observe-and-act/testing/synthetic-monitoring/set-up/grafana-oss-enterprise) | Synthetic monitoring in the OSS path requires Grafana Cloud or Grafana Enterprise; it is not a small local tool. |

The gap: a **declarative** multi-step check format with **chained variables**, a **fast local scheduler** (default 60 s, sub-minute intervals allowed), **SQLite history**, a **read-only local dashboard**, and **signed webhook alerts**, all in one small package with no JavaScript runtime and no external services.

`journeywatch` fills that gap. It is not a hosted monitoring service. It is a small tool you run yourself, next to the application you want to watch.

---

## Quickstart

### Install

```bash
# From the tagged release
python -m pip install "git+https://github.com/llnzfr/journeywatch.git@v1.0.0"

# Or from a clone
git clone https://github.com/llnzfr/journeywatch.git
cd journeywatch
python -m pip install .
```

Verify:

```bash
journeywatch --version
# journeywatch 1.0.0 (llnzfr)
```

### Run the local demo

The repository ships a small stateful demo API and two example journeys. No external account or internet access is needed after install.

Terminal 1 — demo API on `127.0.0.1:8089`:

```bash
python examples/demo_api.py --port 8089
```

Demo login: `demo@example.test` / password from `$DEMO_PASSWORD` (default `demo-password`).

Terminal 2 — validate and run the journeys:

```bash
# 1. Static schema check (no network)
journeywatch validate examples/checks

# 2. Run once without touching a database or sending alerts
journeywatch test examples/checks

# 3. Run once, save state and history
journeywatch run examples/checks --db journeywatch.db

# 4. Inspect the result
journeywatch status --db journeywatch.db
journeywatch history checkout-journey --db journeywatch.db

# 5. Start the scheduler and dashboard (no webhook required)
journeywatch serve examples/checks --db journeywatch.db
# Open http://127.0.0.1:8765/
```

`examples/checks/checkout-journey.yaml` is a five-step journey: health check, login, create order, verify order, and `always_run` cleanup. It extracts a token, user id, request id, expiry, order id, and more, then reuses them in later steps. `examples/checks/catalog-health.json` follows a redirect and chains an extracted service name into a second request.

### Enable webhook alerts

`examples/config.json` routes to a webhook URL from `${ALERT_WEBHOOK_URL}` and signs with the secret in `$ALERT_WEBHOOK_SECRET`:

```bash
cp .env.example .env
# Edit .env: set ALERT_WEBHOOK_URL and a long random ALERT_WEBHOOK_SECRET
journeywatch serve examples/checks --config examples/config.json --env-file .env
```

If the webhook URL or secret is missing, runs still work. Alerts stay in the outbox as `pending` with an error that names the missing variable. Every following run or scheduler tick retries pending alerts. The config's relative database path (`journeywatch.db`) resolves to `examples/journeywatch.db`; add `--db journeywatch.db` to keep it in the current directory instead.

> Use a real receiver for `ALERT_WEBHOOK_URL` if you want delivery. `example.invalid` in `.env.example` is only a placeholder.

---

## Check reference

A check is one YAML (`.yaml`/`.yml`) or JSON file in a checks directory. Unknown fields are rejected, so typos do not become silent behavior.

```yaml
version: 1
name: checkout-journey          # lowercase slug, 2–64 chars: [a-z0-9][a-z0-9_-]*
description: "Login, create an order, read it back and clean up."
interval_seconds: 60            # 0.1–86400, default 60
timeout_seconds: 5              # 0.05–60 per request, default 10
failure_threshold: 2            # 1–20 consecutive failures -> down, default 2
success_threshold: 1            # 1–20 consecutive passes -> recovered, default 1
follow_redirects: false         # default false
tags: [shop, critical]
variables:
  base_url: "${JOURNEY_BASE_URL:-http://127.0.0.1:8089}"
  sku: "SKU-TEA-01"
steps:
  - id: login                   # unique per check
    name: "Demo user can log in"
    method: POST                # GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS
    url: "{{base_url}}/login"
    headers:
      Content-Type: "application/json"
    json:
      email: "demo@example.test"
      password: "${DEMO_PASSWORD:-demo-password}"
    expect:
      status: 200               # int or list; default is any 2xx
      max_duration_ms: 2000
      json_path:
        - path: "$.token"
          type: string
          exists: true
        - path: "$.user.id"
          equals: 42
    extract:
      - name: token
        from: json_path
        path: "$.token"
  - id: cleanup
    method: DELETE
    url: "{{base_url}}/orders/{{order_id}}"
    headers:
      Authorization: "Bearer {{token}}"
    always_run: true            # runs even after an earlier failure
    expect:
      status: 204
```

### Top-level fields

| Field | Type | Rules |
| --- | --- | --- |
| `version` | integer | Must be `1`. |
| `name` | string | Unique per directory; regex `^[a-z0-9][a-z0-9_-]{1,63}$`. |
| `description` | string | Up to 500 characters; optional. |
| `interval_seconds` | number | `0.1`–`86400`; default `60`. |
| `timeout_seconds` | number | `0.05`–`60` per request; default `10`. |
| `failure_threshold` | integer | `1`–`20`; default `2`. |
| `success_threshold` | integer | `1`–`20`; default `1`. |
| `follow_redirects` | boolean | Default `false`. With `false`, a 3xx response is returned as the step status. |
| `tags` | list of strings | Up to 10 labels, 1–32 printable chars each; duplicates removed. |
| `variables` | mapping | Up to 50 names (`[A-Za-z_][A-Za-z0-9_]{0,39}`) with string/number/boolean values; stored as strings. |
| `steps` | list | 1–50 ordered steps. |

### Step fields

| Field | Type | Notes |
| --- | --- | --- |
| `id` | string | Required, unique; `^[a-z][a-z0-9_-]{0,39}$`. |
| `name` | string | Optional label, 1–100 printable chars; defaults to `id`. |
| `method` | string | Default `GET`. |
| `url` | string | Required. Absolute `http(s)://` URL, or a template that starts with `{{`/`${`. |
| `headers` | mapping | Up to 30; valid header names, no duplicate names (case-insensitive), scalars converted to strings. No CR/LF. |
| `query` | mapping | Up to 30; appended with URL encoding. |
| `json` | any JSON value | Serialized compactly as UTF-8 and sent with `Content-Type: application/json` if no content type is set. |
| `body` | string | Raw text body; default content type `text/plain; charset=utf-8`. Cannot be combined with `json`. HEAD steps cannot have a payload. |
| `expect` | mapping | Assertions evaluated after the response is read. |
| `extract` | list | Up to 20 values saved as variables for later steps. |
| `always_run` | boolean | Default `false`. Runs after an earlier failure, even if normal steps are skipped. |

### Assertions (`expect`)

| Field | Behavior |
| --- | --- |
| `status` | Integer or list of integers (100–599). Default: any status from 200 to 299. |
| `max_duration_ms` | Step must finish within this many milliseconds (0.1–600000). |
| `body_contains` | String or list of strings; each must appear in the decoded body. `${ENV}` and `{{var}}` are expanded. |
| `body_regex` | String or list of strings, compiled on the raw template then searched after interpolation. Patterns that look prone to catastrophic backtracking are rejected. |
| `json_path` | One rule or a list of up to 30 rules. Each rule needs `path` plus at least one of `exists`, `equals`, `not_equals`, `type` (`string`, `integer`, `number`, `boolean`, `array`, `object`, `null`). `equals`/`not_equals` support template strings. |

All assertions are checked. Failures are combined into one sanitized error (up to 8 shown, then `(+N more)`). A step only extracts values when all of its assertions pass.

### JSONPath subset

Supported: `$`, `.key`, `['key']`, `["key"]`, `[index]` (non-negative). Examples: `$.user.id`, `$.items[0].sku`, `$['a.b']`.

Not supported: wildcards (`*`), recursive descent (`..`), filters, slices, negative indexes. This is deliberate: the subset is small, predictable, and rejects anything else at validation time.

### Extracting and chaining values

Each `extract` entry names a variable and a source:

| `from` | Extra fields | Result |
| --- | --- | --- |
| `json_path` | `path` | JSON value converted to text: booleans become `true`/`false`, numbers use their string form, arrays/objects become compact JSON. `null` is an error. |
| `header` | `header` | Response header value, case-insensitive lookup. |
| `regex` | `pattern`, optional `group` | Captured group from the decoded body. Default group is `1` when the pattern has a capturing group, otherwise `0`. Patterns are static (not interpolated). |
| `status` | — | Final HTTP status code as text. |
| `body` | — | Decoded body, up to 4096 characters. |

Rules:

- Extracted names must be unique inside one check and cannot shadow static `variables`.
- Extracted values are kept in memory only. They are never written to SQLite or returned by the API/dashboard.
- An extraction failure fails the step. Later normal steps are skipped; `always_run` steps still run.
- Extracted values longer than 4096 characters fail with a short error.

### Templates and secrets

Two placeholder forms are expanded in one pass:

- `{{var}}` — a static variable or a value extracted by an earlier step.
- `${ENV}` — an environment variable. `${ENV:-default}` uses `default` when `ENV` is not set (an empty value counts as set).

Rules that matter for safety:

- Replacements are **never rescanned**. If an extracted value contains `${SOME_ENV}` or `{{other_var}}`, it is sent literally; it cannot pull another secret into a request.
- A **static** `variables` value may contain `${ENV}` (useful for `base_url: "${JOURNEY_BASE_URL:-http://127.0.0.1:8089}"`). It is resolved once on first use.
- An environment value that contains `{{var}}` is also not expanded.
- Header names/values and the URL reject CR, LF, NUL, and other control characters after interpolation. Header values must also fit in Latin-1.
- A URL must resolve to an absolute `http://` or `https://` URL.
- Put secrets in environment variables or an env file read by `--env-file`. If you hardcode a secret in a check file, it is stored in SQLite as part of the check configuration, because check files are code.

### HTTP behavior

- Uses `urllib.request` with system certificate verification for HTTPS.
- Reads at most **1 MiB** per response; extra bytes are discarded (`response_bytes` shows 1048576 when truncated).
- No cookie jar is kept between steps. Extract a cookie/token value and send it as a header if you need it.
- Default headers: `User-Agent: journeywatch/1.0.0 (+https://github.com/llnzfr/journeywatch)`, `Accept: */*`; overridable.
- Error messages are sanitized: known secret and extracted values (3+ chars) are replaced with `[REDACTED]`, and messages are capped at 1200 characters. Response bodies, resolved URLs, and request headers are not stored.

---

## State machine and alerts

Each check has a state: `pending`, `up`, or `down`.

- A passing run from `pending` or `up` makes the check `up`. No alert is created.
- A failing run from `pending` or `up` sets state to `down` only when `consecutive_failures >= failure_threshold`. That transition creates one `check.failed` alert and resets `status_since`.
- Failing runs while already `down` stay `down` and do not create another alert.
- A passing run while `down` sets state to `up` only when `consecutive_successes >= success_threshold`. That transition creates one `check.resolved` alert.
- Any pass resets the failure counter; any failure resets the success counter.
- `status_since` changes only on a real state transition.

Every transition alert is written in the **same SQLite transaction** as the run and state update, so a crash cannot leave a state change without its outbox entry.

### Webhook request

`journeywatch` sends `POST` with the JSON payload stored in the alert. Headers:

```text
Content-Type: application/json; charset=utf-8
User-Agent: journeywatch/1.0.0
X-Journeywatch-Event: check.failed | check.resolved
X-Journeywatch-Timestamp: <unix seconds>
X-Journeywatch-Signature: sha256=<hex>
```

Signature calculation:

```text
message   = "<timestamp>." + raw_request_body
signature = "sha256=" + hex(HMAC_SHA256(secret, message))
```

Verify it against the raw body bytes before parsing JSON. Use a constant-time comparison in your receiver.

Example payload (also stored in the outbox):

```json
{
  "watermark": "llnzfr",
  "tool": "journeywatch",
  "version": "1.0.0",
  "event": "check.failed",
  "created_at": "2026-12-27T10:05:00Z",
  "check": {"name": "checkout-journey", "description": "Login, create an order...", "tags": ["shop", "critical"]},
  "state": {"status": "down", "previous_status": "up", "status_since": "2026-12-27T10:05:00Z", "consecutive_failures": 2, "consecutive_successes": 0},
  "run": {"id": 5, "ok": false, "started_at": "2026-12-27T10:04:59Z", "finished_at": "2026-12-27T10:05:00Z", "duration_ms": 412.3, "failed_step": "verify_order", "error": "status 500 not in allowed [200]"},
  "steps": [{"id": "health", "ok": true, "skipped": false, "status_code": 200, "duration_ms": 41.2, "error": null}]
}
```

Delivery rules:

- Any 2xx response marks the alert `delivered` with `attempts` incremented and `delivered_at` set.
- A non-2xx response, timeout, connection error, missing `secret_env` value, or unresolvable webhook URL leaves the alert `pending`, increments `attempts`, and records a short `last_error` (never the secret or URL credentials).
- Pending alerts are retried on every scheduler tick and every `journeywatch run`. Delivery is at-least-once: if your receiver processes a request and then times out before replying, the same alert can arrive again. Deduplicate with `payload.run.id` + `payload.event`.
- The webhook URL may be a literal `http(s)://` URL or a template such as `${ALERT_WEBHOOK_URL}`. Prefer environment variables when the URL contains a token.
- Alert payloads include step ids, status codes, durations, and sanitized error strings. They never include secrets, resolved URLs, request/response bodies, headers, or extracted values.

---

## Scheduler

`journeywatch serve` starts a local scheduler and dashboard. `journeywatch run` does one pass without background threads.

- The first run of a check starts immediately after it is loaded.
- Later runs are scheduled `interval_seconds` after the previous run finishes, with optional positive jitter: `interval * (1 + jitter_fraction * random())`, where `0 <= jitter_fraction <= 0.5` (default `0.1`).
- A check never overlaps with itself. If a run takes longer than its interval, the next run waits.
- Up to `max_workers` checks run in parallel (`1`–`16`, default `4`).
- Check files are reloaded every `reload_seconds` (`0.2`–`3600`, default `5`). New files are registered and scheduled immediately. Removed files stop being scheduled, but their database history stays.
- Invalid or duplicate files are skipped and shown in the dashboard warning banner and `scheduler` JSON snapshot. Last-known-good versions of previously loaded checks stay active. If the checks directory disappears, loaded checks keep running and the reload error is reported.
- Retention pruning runs at startup and at most once per hour: runs older than `retention_days` are deleted; delivered alerts older than `retention_days` are deleted. Pending alerts are kept.
- Environment variables are read once when `serve` starts. Restart the process to rotate secrets.
- `stop` waits for in-flight runs, cancels queued ones, and closes the database cleanly.

The demo API and the example checks use short local requests. For real use, pick an interval that fits your target and keep jitter enabled so many checks do not fire at the same instant.

---

## Dashboard

The dashboard is a read-only loopback web page with no external assets.

```bash
journeywatch serve examples/checks --config examples/config.json --env-file .env
# journeywatch dashboard: http://127.0.0.1:8765/
```

Endpoints:

| Endpoint | Purpose |
| --- | --- |
| `GET /` | Single-page dashboard: summary cards, journeys table, history panel, alert outbox, reload warnings. Auto-refreshes every 10 seconds. |
| `GET /api/health` | `{"ok":true,"service":"journeywatch","version":"1.0.0","watermark":"llnzfr"}` |
| `GET /api/status?window_hours=24` | Check summaries (state, uptime in window, run counts, averages, last run/error, pending alerts) plus scheduler snapshot and reload errors. `window_hours` is `0.1`–`720`. |
| `GET /api/history?check=NAME&limit=50` | Run history, newest first. `check` is optional; `limit` is `1`–`500`. Unknown check returns 404. |
| `GET /api/alerts?check=NAME&limit=30` | Outbox entries with parsed payloads. `check` is optional; `limit` is `1`–`500`. |

The page renders all data with `textContent` and DOM nodes, never `innerHTML`. Every response carries `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and a strict `Content-Security-Policy` that allows only inline style/script and same-origin connections. Non-`GET` methods return `405` with `Allow: GET`.

The dashboard has **no login and no TLS**. The default bind address is `127.0.0.1`. If you change `host` to expose it on a network, put it behind your own authenticating reverse proxy. The API never returns stored check templates, resolved URLs, request/response bodies, or extracted values.

---

## Configuration

`--config` points to a JSON file. Relative `database` paths resolve against the config file's directory. With no config, the defaults below apply.

```json
{
  "database": "journeywatch.db",
  "host": "127.0.0.1",
  "port": 8765,
  "jitter_fraction": 0.1,
  "max_workers": 4,
  "reload_seconds": 5,
  "retention_days": 30,
  "webhook": {
    "url": "${ALERT_WEBHOOK_URL}",
    "secret_env": "ALERT_WEBHOOK_SECRET",
    "timeout_seconds": 5
  }
}
```

| Field | Rules | Default |
| --- | --- | --- |
| `database` | Non-empty path; relative to config directory | `journeywatch.db` |
| `host` | Non-empty string | `127.0.0.1` |
| `port` | Integer `1`–`65535` | `8765` |
| `jitter_fraction` | Number `0`–`0.5` | `0.1` |
| `max_workers` | Integer `1`–`16` | `4` |
| `reload_seconds` | Number `0.2`–`3600` | `5` |
| `retention_days` | Integer `1`–`3650` | `30` |
| `webhook` | `null` or object: `url` (absolute `http(s)` or `${VAR}` template), `secret_env` (env variable name holding the HMAC secret), `timeout_seconds` (`0.1`–`30`) | `null` |

Unknown config fields are rejected. Secrets never appear in the config file: `webhook.secret_env` stores only the **name** of an environment variable.

### Env files (`--env-file`)

A simple `KEY=VALUE` file. Blank lines and `#` comments are ignored. `export KEY=VALUE` is accepted. Values can use single quotes (literal) or double quotes (JSON string escapes). Unquoted lines drop a trailing ` # comment`. Invalid lines stop the command with exit code 2 and an error that names the line, without printing values.

Values from the **process environment win** over values in the file. This lets you override a local `.env` in CI or a shell.

---

## CLI reference

```text
journeywatch --version
journeywatch validate PATH [--json]
journeywatch test PATH [--env-file FILE] [--json]
journeywatch run PATH [--db DB] [--config FILE] [--env-file FILE] [--json]
journeywatch status [CHECK] [--db DB] [--config FILE] [--json]
journeywatch history CHECK [--db DB] [--config FILE] [--limit N] [--json]
journeywatch alerts [CHECK] [--db DB] [--config FILE] [--limit N] [--json]
journeywatch serve CHECKS_DIR [--config FILE] [--db DB] [--host HOST] [--port PORT] [--env-file FILE] [--no-scheduler]
```

`PATH` can be one check file or a directory. `status`, `history`, `alerts`, and `serve` resolve the database from `--db`, then `--config`, then `journeywatch.db`.

Exit codes:

- `0` — success; for `run`/`test`, every valid check passed.
- `1` — a check failed, or check validation failed, or `validate`/`test` found no check files.
- `2` — usage error, missing file/directory/database, invalid config/env file, or server bind failure.

Human output is meant to be read; `--json` gives stable structures for scripts. `test` never writes a database and never sends alerts. `run` writes runs and state, and retries pending alerts when a webhook is configured. When any check file in the input is invalid, both commands exit 1: `test` still runs the valid files so one pass shows every failure, while `run` stops before opening the database.

---

## Data model and privacy

SQLite in WAL mode with `synchronous=NORMAL` and `foreign_keys=ON`. Tables:

- `checks` — name, source filename, description, canonical JSON of the normalized check configuration (templates only, with `${ENV}` names unresolved), SHA-256 digest, timestamps.
- `check_state` — current state (`pending`/`up`/`down`), `status_since`, consecutive failures/successes, last run summary and sanitized error.
- `runs` — one row per run: timestamps, ok flag, duration, failed step, sanitized error, JSON steps (`id`, `name`, `method`, URL **template**, ok/skipped, status code, duration, sanitized error, `response_bytes`, extracted variable **names** only).
- `alerts` — outbox rows: check, run id, event, created time, canonical JSON payload (sanitized), status, attempts, last error, delivered time.

What is **not** stored: environment values, webhook secrets, resolved URLs, request headers or bodies, response headers or bodies, extracted values. Filenames and descriptions are stored and shown in the dashboard.

Keep these limits in mind:

- A secret written directly into a check file is stored as part of the check configuration. Use `${ENV}` placeholders.
- A webhook URL with a literal token in `config.json` is stored there in plain text and could appear in local process listings. Use an environment placeholder instead.
- Sanitization replaces known values of 3+ characters, but cannot catch a secret that appears only in a transformed form inside a third-party error message. Error text is capped and generated by this tool wherever possible.
- The SQLite file itself is not encrypted. Protect it with normal filesystem permissions and backups.

---

## Testing and CI

```bash
python -m pip install .
python -m unittest discover -s tests -v
```

There are **233 tests** using only `unittest`, covering:

- strict YAML/JSON validation (defaults, bounds, duplicates, unknown fields, regex safety, extract rules, YAML anchors rejected);
- JSONPath subset parsing and evaluation, type matching;
- HTTP engine with a local stateful test API: chaining, headers, query encoding, typed JSON bodies, redirects, timeouts, duration limits, response truncation, HEAD, all assertion types, all extraction sources, `always_run`, skip behavior, error sanitization, template-injection resistance;
- SQLite state machine, thresholds, alert outbox, retries, retention, WAL, persistence;
- HMAC signing, webhook delivery, retries, missing secrets, local receiver verification;
- scheduler lifecycle, reload, invalid/duplicate files, directory loss, jitter, overlap prevention, worker pool, failure/recovery alerts;
- dashboard endpoints, security headers/CSP, read-only method rejection, history/alerts filters, error handling;
- CLI commands, exit codes, env files, JSON output, config-relative databases, live `serve` subprocess with and without the scheduler.

GitHub Actions runs the suite on Ubuntu with Python 3.11, 3.12, 3.13, 3.14 and on Windows with Python 3.12, then runs a CLI smoke test against the demo API.

---

## Project layout

```text
journeywatch/
├── assets/banner.svg
├── examples/
│   ├── config.json
│   ├── demo_api.py
│   └── checks/
│       ├── catalog-health.json
│       └── checkout-journey.yaml
├── src/journeywatch/
│   ├── alerts.py       # payload builder + HMAC webhook delivery
│   ├── check.py        # schema, YAML/JSON loading, validation
│   ├── cli.py          # commands and output
│   ├── config.py       # config + env files
│   ├── dashboard.py    # read-only loopback HTTP server + UI
│   ├── engine.py       # interpolation, HTTP steps, assertions, extraction
│   ├── jsonpath.py     # JSONPath subset
│   ├── scheduler.py    # reload, jitter, worker pool, alert dispatch
│   ├── storage.py      # SQLite WAL, state machine, summaries
│   ├── util.py         # time and JSON helpers
│   └── yamlio.py       # dependency-free YAML reader/writer
├── tests/
├── .github/workflows/ci.yml
├── .env.example
├── CHANGELOG.md
└── LICENSE
```

---

## Honest limits

- Checks are declarative HTTP steps. There is **no embedded script runtime** (no JavaScript or Python steps). If you need arbitrary logic, this is not that tool.
- JSONPath is a small subset: no wildcards, filters, slices, or recursive descent. Regex extraction patterns are static and must compile at validation time.
- No dependencies between checks, no shared variables across checks, no check groups. One check = one journey.
- Single-node only. The scheduler uses threads in one process and a local SQLite file. There is no leader election, distributed lock, or remote agent.
- Alerts go to one webhook endpoint. There are no built-in email, Slack, ntfy, or SMS senders; use a small receiver to forward or translate the signed payload.
- Retries happen while a process is running (`serve` ticks, or `run`). If nothing runs, pending alerts wait in SQLite.
- Delivery is at-least-once, not exactly-once. Deduplicate on the receiver side.
- The dashboard is read-only, unauthenticated, and plain HTTP on loopback. No multi-user roles, no remote write actions, no retention editing from the UI.
- No TLS termination, client certificates, custom proxy settings, or cookie jar. System CA verification is used for HTTPS.
- Secrets and env files are read at process start; rotation requires a restart.
- Uptime percentages are simple counts over stored runs in the selected window, not time-weighted SLIs. Pruned runs reduce the window sample.
- Response bodies are capped at 1 MiB and extracted values at 4096 characters.
- Tested on Linux and Windows CI. macOS is not in the CI matrix.

---

## Research notes

- **Problem and gap research window:** 2026-12-27 16:37:07 UTC → 17:11:15 UTC (34 min 08 s).
- **Key finding:** existing options either stop at single-request monitors (Uptime Kuma), keep multi-step suites behind alpha limits and 10-minute minimum intervals (Gatus), require heavier stacks or hosted services (OneUptime, Grafana), or offer no simple declarative chaining with local SQLite history plus a signed outbox.
- **Design decisions taken from that research:** YAML/JSON steps with no scripting runtime; extraction and interpolation (`{{var}}`, `${ENV}`) instead of hand-written glue code; `always_run` cleanup steps; local scheduler with jitter and concurrency; SQLite with retention; read-only dashboard; durable alert outbox with `failure_threshold`, `success_threshold`, and resolved events; secrets only from the environment, never persisted.
- **Not done here:** no hosted service was tested, and no claim is made about every feature of the cited tools beyond the reviewed documentation and issue linked above.

---

## Roadmap

- [ ] Check dependencies and tags-based groups (for example, run checkout only when auth is up).
- [ ] Response assertions for headers/cookies and a small JSON Schema subset.
- [ ] Additional alert sinks (email/SMTP, ntfy, Slack-compatible webhook formatter) using the same durable outbox.
- [ ] Expanded JSONPath (wildcards and simple filters) with a safety cap and validation tests.
- [ ] Maintenance windows and per-check mute/silence rules for planned deploys.
- [ ] Dashboard history export (CSV/JSON) and per-step latency sparklines.
- [ ] Packaging: signed release artifacts, PyPI publishing, and service unit examples for systemd and Windows Task Scheduler.

---

## Support

`journeywatch` is free and MIT licensed. If it helps your work, you can support development:

- **BTC:** `bc1qnj5js9852vjmumhcdaha4mnhc7xts35s72cgwj`
- **ETH:** `0x4d294f2d6Aa0561c57BaBF7Bb232F51cC478Ccbe`
- **SOL:** `2td52UovFixDkG745QpEkVZaACpBnH1EdDWKej9oihLy`
- **Web:** [7owy.fun](https://7owy.fun)

---

## License

MIT © 2026 llnzfr. See [LICENSE](LICENSE).
