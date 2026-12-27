"""Read-only local dashboard (loopback HTTP server, no external assets)."""

from __future__ import annotations

import json
import math
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import WATERMARK, __version__
from .util import utc_now_iso

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
}

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>journeywatch — local synthetic journeys</title>
<style>
:root {
  --bg: #07141f; --bg2: #0b2030; --panel: #0e2638; --panel2: #123146; --line: #1f4258;
  --text: #e6f1f5; --muted: #8aa7b5; --accent: #2dd4bf; --orange: #fb923c;
  --up: #34d399; --down: #f87171; --wait: #fbbf24;
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
  --sans: system-ui, -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
}
* { box-sizing: border-box; }
body { margin: 0; background: radial-gradient(1200px 500px at 85% -10%, #12384d 0%, var(--bg) 55%); color: var(--text); font-family: var(--sans); font-size: 15px; line-height: 1.45; }
.hidden { display: none !important; }
.topbar { display: flex; flex-wrap: wrap; gap: 14px; align-items: center; justify-content: space-between; padding: 20px clamp(16px, 4vw, 44px); border-bottom: 1px solid var(--line); background: rgba(7,20,31,.82); backdrop-filter: blur(6px); position: sticky; top: 0; z-index: 5; }
.brand { display: flex; align-items: center; gap: 14px; }
.mark { display: inline-grid; place-items: center; width: 46px; height: 46px; border-radius: 12px; background: linear-gradient(135deg, var(--accent), #0f766e 65%, var(--orange)); color: #04212a; font-weight: 800; font-size: 20px; letter-spacing: -.5px; box-shadow: 0 0 0 1px #ffffff22, 0 8px 24px #0006; }
.brand h1 { margin: 0; font-size: 21px; letter-spacing: .2px; }
.brand p { margin: 2px 0 0; color: var(--muted); font-size: 12.5px; }
.actions { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.dot { width: 9px; height: 9px; border-radius: 50%; display: inline-block; background: #64748b; }
.dot.live { background: var(--accent); box-shadow: 0 0 0 4px #2dd4bf22; }
.dot.dead { background: var(--down); }
select, button { font: inherit; color: var(--text); background: var(--panel); border: 1px solid var(--line); border-radius: 9px; padding: 7px 11px; }
button { cursor: pointer; transition: border-color .15s, background .15s; }
button:hover { border-color: var(--accent); background: var(--panel2); }
button:focus-visible, select:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
button.small { padding: 5px 10px; font-size: 12.5px; }
main { max-width: 1240px; margin: 0 auto; padding: clamp(16px, 3vw, 32px); display: grid; gap: 20px; }
.muted { color: var(--muted); }
.small { font-size: 12px; }
.error { color: var(--down); }
.banner { border: 1px solid #f59e0b66; background: #f59e0b14; color: #fde68a; border-radius: 12px; padding: 12px 16px; font-size: 13px; }
.banner strong { display: block; margin-bottom: 4px; color: #fcd34d; }
.stats { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 12px; }
.stat { background: linear-gradient(160deg, var(--panel2), var(--panel)); border: 1px solid var(--line); border-radius: 14px; padding: 14px 16px; display: flex; flex-direction: column; gap: 3px; min-height: 84px; justify-content: center; }
.stat-value { font-size: 25px; font-weight: 750; font-variant-numeric: tabular-nums; letter-spacing: -.5px; }
.stat-label { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .07em; }
.tone-up .stat-value { color: var(--up); } .tone-down .stat-value { color: var(--down); } .tone-wait .stat-value { color: var(--wait); } .tone-warn .stat-value { color: var(--orange); }
.panel { background: rgba(14,38,56,.86); border: 1px solid var(--line); border-radius: 16px; overflow: hidden; box-shadow: 0 14px 40px #00000033; }
.panel-head { display: flex; flex-wrap: wrap; gap: 8px; align-items: baseline; justify-content: space-between; padding: 16px 18px 12px; }
.panel h2 { margin: 0; font-size: 16px; letter-spacing: .02em; }
.panel-sub { padding: 0 18px 14px; color: var(--muted); font-size: 12.5px; }
.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; }
th { text-align: left; font-size: 11px; text-transform: uppercase; letter-spacing: .08em; color: var(--muted); font-weight: 600; padding: 10px 18px; border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); background: #0a1d2c; white-space: nowrap; }
td { padding: 14px 18px; border-bottom: 1px solid #17364a; vertical-align: top; }
tbody tr { cursor: pointer; transition: background .12s; }
tbody tr:hover { background: #123c5233; }
tbody tr.selected { background: #2dd4bf12; box-shadow: inset 3px 0 0 var(--accent); }
tbody tr:last-child td { border-bottom: 0; }
.journey-name { font-weight: 680; font-family: var(--mono); font-size: 14px; overflow-wrap: anywhere; }
.tags { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 6px; }
.tag { font-size: 11px; color: #a5f3fc; background: #0e749022; border: 1px solid #0e749066; border-radius: 999px; padding: 1px 8px; }
.badge { display: inline-block; font-size: 11px; font-weight: 750; letter-spacing: .08em; padding: 3px 9px; border-radius: 999px; border: 1px solid transparent; white-space: nowrap; }
.badge.up { color: var(--up); background: #34d39918; border-color: #34d39955; }
.badge.down { color: var(--down); background: #f8717118; border-color: #f8717155; }
.badge.pending { color: var(--wait); background: #fbbf2414; border-color: #fbbf2444; }
.uptime { display: flex; align-items: center; gap: 8px; }
.uptime-num { font-variant-numeric: tabular-nums; font-weight: 650; min-width: 52px; }
.bar { height: 6px; flex: 1; min-width: 64px; border-radius: 999px; background: #16384d; overflow: hidden; }
.bar i { display: block; height: 100%; border-radius: inherit; background: linear-gradient(90deg, var(--accent), var(--up)); }
.empty { padding: 26px 18px; color: var(--muted); text-align: center; }
.run-card { border-top: 1px solid #17364a; padding: 13px 18px; }
.run-card:first-child { border-top: 0; }
.run-head { display: flex; flex-wrap: wrap; gap: 8px; justify-content: space-between; align-items: center; }
.run-head > div:first-child { display: flex; flex-wrap: wrap; gap: 9px; align-items: center; }
.run-id { font-family: var(--mono); font-size: 13px; }
.steps { margin-top: 9px; display: grid; gap: 4px; }
.step { display: flex; flex-wrap: wrap; gap: 8px; align-items: baseline; font-family: var(--mono); font-size: 12px; padding: 5px 8px; border-radius: 7px; background: #0a1c2b; border: 1px solid #153448; }
.step-mark { font-weight: 700; width: 34px; }
.step.ok .step-mark { color: var(--up); } .step.fail .step-mark { color: var(--down); } .step.skip .step-mark { color: var(--muted); }
.step-id { font-weight: 650; } .step-meta { color: var(--muted); } .step-error { color: #fca5a5; flex-basis: 100%; }
.alert-row { display: grid; grid-template-columns: minmax(110px, 150px) minmax(100px, 1fr) minmax(150px, 1.4fr) minmax(140px, 1.3fr); gap: 10px; align-items: baseline; padding: 11px 18px; border-top: 1px solid #17364a; font-size: 13px; }
.alert-row:first-child { border-top: 0; }
.event-tag { font-family: var(--mono); font-size: 11.5px; font-weight: 650; padding: 2px 7px; border-radius: 6px; width: fit-content; white-space: nowrap; }
.event-tag.failed { color: #fecaca; background: #7f1d1d55; }
.event-tag.resolved { color: #bbf7d0; background: #14532d66; }
.alert-check { font-family: var(--mono); overflow-wrap: anywhere; }
.delivery { font-size: 12px; overflow-wrap: anywhere; }
.delivery.delivered { color: var(--up); } .delivery.pending { color: var(--wait); }
footer { text-align: center; color: var(--muted); font-size: 12px; padding: 4px 0 26px; }
@media (max-width: 1000px) { .stats { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
@media (max-width: 640px) {
  .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .alert-row { grid-template-columns: 1fr; gap: 3px; }
  .panel-head { padding-bottom: 8px; }
  .brand h1 { font-size: 18px; }
  th, td { padding-left: 12px; padding-right: 12px; }
  .run-card, .alert-row { padding-left: 12px; padding-right: 12px; }
}
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <span class="mark" aria-hidden="true">jw</span>
    <div>
      <h1>journeywatch</h1>
      <p>local-first synthetic journeys · <span id="version">__VERSION__</span> · loopback dashboard</p>
    </div>
  </div>
  <div class="actions">
    <span class="dot" id="status-dot" aria-hidden="true"></span>
    <span class="muted small" id="updated" role="status">loading…</span>
    <select id="window-select" aria-label="Uptime window">
      <option value="1">1 hour</option>
      <option value="6">6 hours</option>
      <option value="24" selected>24 hours</option>
      <option value="168">7 days</option>
    </select>
    <button id="refresh-btn" type="button">Refresh</button>
  </div>
</header>
<main>
  <div id="reload-errors" class="banner hidden" role="alert"></div>
  <section class="stats" id="stats" aria-label="Summary"></section>

  <section class="panel" aria-labelledby="journeys-title">
    <div class="panel-head">
      <h2 id="journeys-title">Journeys</h2>
      <span class="muted small">Results are written by the scheduler or <code>journeywatch run</code>. Click a row to inspect runs.</span>
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr><th scope="col">Journey</th><th scope="col">Status</th><th scope="col">Last run</th><th scope="col">Uptime</th><th scope="col"></th></tr>
        </thead>
        <tbody id="checks-body"></tbody>
      </table>
    </div>
    <div id="empty-checks" class="empty hidden">No journeys registered yet. Start <code>journeywatch serve checks/</code> or run <code>journeywatch run checks/</code>.</div>
  </section>

  <section class="panel hidden" id="history-panel" aria-labelledby="history-title">
    <div class="panel-head">
      <h2 id="history-title">History</h2>
      <button id="history-close" class="small" type="button">Close</button>
    </div>
    <div class="panel-sub">Newest runs first. Step errors are sanitized before storage; secrets and resolved URLs are never shown.</div>
    <div id="history-list"></div>
  </section>

  <section class="panel" aria-labelledby="alerts-title">
    <div class="panel-head">
      <h2 id="alerts-title">Alerts</h2>
      <span class="muted small">Signed webhook outbox · newest first</span>
    </div>
    <div id="alerts-list"></div>
  </section>
  <footer>llnzfr · journeywatch __VERSION__ · data stays in your local SQLite database</footer>
</main>
<script>
"use strict";
const state = { selected: null, history: [], windowHours: 24 };
const $ = (id) => document.getElementById(id);

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [key, value] of Object.entries(attrs)) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = value;
      else if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? "" : String(value));
    }
  }
  for (const kid of children.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    node.appendChild(typeof kid === "string" || typeof kid === "number" ? document.createTextNode(String(kid)) : kid);
  }
  return node;
}

function fmtTime(iso) {
  if (!iso) return "never";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString();
}
function fmtMs(ms) {
  if (ms === null || ms === undefined) return "—";
  if (ms >= 1000) return (ms / 1000).toFixed(2) + " s";
  return (Math.round(ms * 10) / 10) + " ms";
}
function badge(status) {
  const label = { up: "UP", down: "DOWN", pending: "WAITING" }[status] || String(status).toUpperCase();
  return el("span", { class: "badge " + status }, label);
}
async function getJSON(url) {
  const res = await fetch(url, { headers: { "Accept": "application/json" }, cache: "no-store" });
  let data = null;
  try { data = await res.json(); } catch (err) { data = null; }
  if (!res.ok) throw new Error((data && data.error) || ("HTTP " + res.status));
  return data;
}

function renderStats(checks, pending) {
  const counts = { up: 0, down: 0, pending: 0 };
  let runs = 0, okRuns = 0;
  checks.forEach((c) => {
    counts[c.status] = (counts[c.status] || 0) + 1;
    runs += c.runs_in_window;
    okRuns += c.ok_runs_in_window;
  });
  const uptime = runs ? (100 * okRuns / runs).toFixed(1) + "%" : "—";
  const cards = [
    ["Journeys", String(checks.length), ""],
    ["Up", String(counts.up), "tone-up"],
    ["Down", String(counts.down), "tone-down"],
    ["Waiting", String(counts.pending), "tone-wait"],
    ["Uptime · " + state.windowHours + "h", uptime, ""],
    ["Pending alerts", String(pending), pending ? "tone-warn" : ""],
  ];
  const box = $("stats");
  box.replaceChildren();
  cards.forEach(([label, value, tone]) => {
    box.appendChild(el("div", { class: "stat " + tone }, el("span", { class: "stat-value" }, value), el("span", { class: "stat-label" }, label)));
  });
}

function renderChecks(checks) {
  const tbody = $("checks-body");
  tbody.replaceChildren();
  const empty = $("empty-checks");
  if (!checks.length) { empty.classList.remove("hidden"); return; }
  empty.classList.add("hidden");
  checks.forEach((c) => {
    const nameCell = el("td", { class: "journey-cell" },
      el("div", { class: "journey-name" }, c.name),
      c.description ? el("div", { class: "muted small" }, c.description) : null,
      (c.tags && c.tags.length) ? el("div", { class: "tags" }, ...c.tags.map((t) => el("span", { class: "tag" }, t))) : null,
      c.last_ok === false ? el("div", { class: "error small" }, "step " + (c.last_failed_step || "?") + ": " + (c.last_error || "failed")) : null
    );
    const pct = c.uptime_pct === null ? null : Math.max(0, Math.min(100, c.uptime_pct));
    const uptimeCell = el("td", {},
      el("div", { class: "uptime" },
        el("span", { class: "uptime-num" }, pct === null ? "—" : pct.toFixed(1) + "%"),
        el("div", { class: "bar" }, el("i", { style: "width:" + (pct === null ? 0 : pct) + "%" }))
      ),
      el("div", { class: "muted small" }, c.runs_in_window + " runs · " + c.ok_runs_in_window + " ok · avg " + fmtMs(c.avg_duration_ms))
    );
    const lastCell = el("td", {},
      el("div", {}, fmtTime(c.last_run_at)),
      el("div", { class: "muted small" }, "every " + c.interval_seconds + "s · fail ≥" + c.failure_threshold + " · ok ≥" + c.success_threshold)
    );
    const btn = el("button", { class: "btn small", type: "button", onclick: (ev) => { ev.stopPropagation(); selectCheck(c.name); } }, "History");
    const statusCell = el("td", {}, badge(c.status), el("div", { class: "muted small" }, "since " + fmtTime(c.status_since)));
    const row = el("tr", { "data-check": c.name, class: state.selected === c.name ? "selected" : "" },
      nameCell, statusCell, lastCell, uptimeCell,
      el("td", {}, btn, c.pending_alerts ? el("div", { class: "muted small" }, c.pending_alerts + " pending alert(s)") : null)
    );
    row.addEventListener("click", () => selectCheck(c.name));
    tbody.appendChild(row);
  });
}

function renderHistory() {
  const box = $("history-list");
  box.replaceChildren();
  if (!state.history.length) {
    box.appendChild(el("div", { class: "empty" }, "No runs recorded for this journey yet."));
    return;
  }
  state.history.forEach((run) => {
    const steps = el("div", { class: "steps" });
    (run.steps || []).forEach((step) => {
      const mark = step.skipped ? "SKIP" : (step.ok ? "OK" : "FAIL");
      const cls = step.skipped ? "skip" : (step.ok ? "ok" : "fail");
      steps.appendChild(el("div", { class: "step " + cls },
        el("span", { class: "step-mark" }, mark),
        el("span", { class: "step-id" }, step.id),
        el("span", { class: "step-meta" }, step.method + (step.status_code !== null && step.status_code !== undefined ? " · " + step.status_code : "") + " · " + fmtMs(step.duration_ms)),
        step.error ? el("span", { class: "step-error" }, step.error) : null
      ));
    });
    box.appendChild(el("div", { class: "run-card" },
      el("div", { class: "run-head" },
        el("div", {},
          el("span", { class: "badge " + (run.ok ? "up" : "down") }, run.ok ? "PASS" : "FAIL"),
          el("span", { class: "run-id" }, "run #" + run.id),
          el("span", { class: "muted" }, fmtTime(run.finished_at))
        ),
        el("div", { class: "muted small" }, fmtMs(run.duration_ms) + (run.failed_step ? " · failed step " + run.failed_step : ""))
      ),
      run.error ? el("div", { class: "error small" }, run.error) : null,
      steps
    ));
  });
}

function renderAlerts(alerts) {
  const box = $("alerts-list");
  box.replaceChildren();
  if (!alerts.length) {
    box.appendChild(el("div", { class: "empty" }, "No alerts yet. Alerts are queued only when a journey crosses its failure or recovery threshold."));
    return;
  }
  alerts.forEach((a) => {
    const payload = a.payload || {};
    const st = payload.state || {};
    const delivery = a.status === "delivered"
      ? "delivered " + fmtTime(a.delivered_at)
      : "pending · attempts " + a.attempts + (a.last_error ? " · " + a.last_error : "");
    box.appendChild(el("div", { class: "alert-row" },
      el("span", { class: "event-tag " + (a.event === "check.failed" ? "failed" : "resolved") }, a.event),
      el("span", { class: "alert-check" }, a.check),
      el("span", { class: "muted small" }, fmtTime(a.created_at) + (st.status ? " · state " + st.status : "")),
      el("span", { class: "delivery " + a.status }, delivery)
    ));
  });
}

async function selectCheck(name) {
  state.selected = name;
  $("history-panel").classList.remove("hidden");
  $("history-title").textContent = "History · " + name;
  document.querySelectorAll("#checks-body tr").forEach((tr) => tr.classList.toggle("selected", tr.getAttribute("data-check") === name));
  $("history-list").replaceChildren(el("div", { class: "empty" }, "Loading runs…"));
  try {
    const data = await getJSON("/api/history?check=" + encodeURIComponent(name) + "&limit=15");
    state.history = data.runs || [];
    renderHistory();
    $("history-panel").scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (err) {
    $("history-list").replaceChildren(el("div", { class: "empty error" }, "Could not load history: " + err.message));
  }
}

let refreshing = false;
async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    const status = await getJSON("/api/status?window_hours=" + encodeURIComponent(state.windowHours));
    $("version").textContent = "v" + status.version;
    renderStats(status.checks, status.pending_alerts);
    renderChecks(status.checks);
    const sched = status.scheduler || {};
    const errs = sched.reload_errors || [];
    const banner = $("reload-errors");
    if (errs.length) {
      banner.replaceChildren(el("strong", {}, "Check reload warnings"), ...errs.map((e) => el("div", {}, (e.file || "checks directory") + ": " + e.error)));
      banner.classList.remove("hidden");
    } else {
      banner.replaceChildren();
      banner.classList.add("hidden");
    }
    const alerts = await getJSON("/api/alerts?limit=30");
    renderAlerts(alerts.alerts || []);
    if (state.selected) {
      const history = await getJSON("/api/history?check=" + encodeURIComponent(state.selected) + "&limit=15");
      state.history = history.runs || [];
      renderHistory();
    }
    $("updated").textContent = "updated " + new Date().toLocaleTimeString();
    $("status-dot").className = "dot live";
  } catch (err) {
    $("updated").textContent = "offline — " + err.message;
    $("status-dot").className = "dot dead";
  } finally {
    refreshing = false;
  }
}

$("refresh-btn").addEventListener("click", refresh);
$("history-close").addEventListener("click", () => {
  state.selected = null;
  $("history-panel").classList.add("hidden");
  document.querySelectorAll("#checks-body tr").forEach((tr) => tr.classList.remove("selected"));
});
$("window-select").addEventListener("change", (ev) => {
  state.windowHours = Number(ev.target.value) || 24;
  refresh();
});
refresh();
setInterval(refresh, 10000);
</script>
</body>
</html>
"""


def _load_parameter(query: dict, name: str, default, *, cast, minimum, maximum):
    raw = query.get(name, [None])[0]
    if raw is None or raw == "":
        return default
    try:
        value = cast(raw)
    except (TypeError, ValueError):
        raise ValueError(f"invalid {name}")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    if value < minimum or value > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _make_handler(store, scheduler):
    class JourneywatchHandler(BaseHTTPRequestHandler):
        server_version = "Journeywatch/" + __version__
        sys_version = ""

        def log_message(self, fmt, *args):  # keep stdout/stderr quiet for the dashboard
            return

        def _send(self, status: int, body: bytes, content_type: str, extra_headers: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in SECURITY_HEADERS.items():
                self.send_header(key, value)
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: int, payload, extra_headers: dict | None = None) -> None:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._send(status, body, "application/json; charset=utf-8", extra_headers)

        def _error(self, status: int, message: str, extra_headers: dict | None = None) -> None:
            self._json(status, {"error": message}, extra_headers)

        def _status_payload(self, query: dict) -> dict:
            window_hours = _load_parameter(query, "window_hours", 24.0, cast=float, minimum=0.1, maximum=720.0)
            checks = store.check_summaries(window_hours=window_hours)
            if scheduler is not None:
                sched = scheduler.snapshot()
            else:
                sched = {"running": False, "loaded": True, "checks": [], "reload_errors": []}
            return {
                "watermark": WATERMARK,
                "tool": "journeywatch",
                "version": __version__,
                "generated_at": utc_now_iso(),
                "window_hours": window_hours,
                "checks": checks,
                "pending_alerts": store.count_pending_alerts(),
                "scheduler": sched,
            }

        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            try:
                if path in ("/", "/index.html"):
                    html = PAGE.replace("__VERSION__", __version__).encode("utf-8")
                    self._send(200, html, "text/html; charset=utf-8")
                    return
                if path == "/favicon.ico":
                    self._send(204, b"", "image/x-icon")
                    return
                if path == "/api/health":
                    self._json(200, {"ok": True, "service": "journeywatch", "version": __version__, "watermark": WATERMARK})
                    return
                if path == "/api/status":
                    try:
                        payload = self._status_payload(query)
                    except ValueError as exc:
                        self._error(400, str(exc))
                        return
                    self._json(200, payload)
                    return
                if path == "/api/history":
                    limit = _load_parameter(query, "limit", 50, cast=int, minimum=1, maximum=500)
                    check = query.get("check", [None])[0] or None
                    if check is not None and check not in store.list_checks():
                        self._error(404, "unknown check")
                        return
                    runs = store.recent_runs(check, limit=limit) if check else store.history(limit=limit)
                    self._json(200, {"check": check, "limit": limit, "runs": runs})
                    return
                if path == "/api/alerts":
                    limit = _load_parameter(query, "limit", 30, cast=int, minimum=1, maximum=500)
                    check = query.get("check", [None])[0] or None
                    if check is not None and check not in store.list_checks():
                        self._error(404, "unknown check")
                        return
                    alerts = store.list_alerts(check, limit=limit)
                    self._json(200, {"alerts": alerts})
                    return
                self._error(404, "not found")
            except ValueError as exc:
                self._error(400, str(exc))
            except Exception:
                # Never leak internals or secret material in an HTTP error body.
                self._error(500, "internal error")

        def _method_not_allowed(self):
            # Drain a small request body so Windows does not reset the connection
            # before the client reads the 405 response.
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except (TypeError, ValueError):
                length = 0
            if length > 0:
                try:
                    self.rfile.read(min(length, 65536))
                except OSError:
                    pass
            self._error(405, "method not allowed; the dashboard is read-only", {"Allow": "GET"})

        def do_POST(self):  # noqa: N802
            self._method_not_allowed()

        def do_PUT(self):  # noqa: N802
            self._method_not_allowed()

        def do_PATCH(self):  # noqa: N802
            self._method_not_allowed()

        def do_DELETE(self):  # noqa: N802
            self._method_not_allowed()

        def do_HEAD(self):  # noqa: N802
            self._method_not_allowed()

        def do_OPTIONS(self):  # noqa: N802
            self._method_not_allowed()

    return JourneywatchHandler


def create_server(store, scheduler=None, *, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    """Create (but do not start) a read-only dashboard HTTP server."""
    handler = _make_handler(store, scheduler)
    server = ThreadingHTTPServer((host, int(port)), handler)
    server.daemon_threads = True
    return server
