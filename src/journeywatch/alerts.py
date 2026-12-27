"""Alert payloads and HMAC-signed webhook delivery."""

from __future__ import annotations

import hashlib
import hmac
import time
import urllib.error
import urllib.request

from . import __version__
from .engine import InterpolationError, interpolate_text
from .util import utc_now_iso

SIGNATURE_HEADER = "X-Journeywatch-Signature"
EVENT_HEADER = "X-Journeywatch-Event"
TIMESTAMP_HEADER = "X-Journeywatch-Timestamp"


class AlertConfigError(ValueError):
    pass


def build_alert_payload(check: dict, result: dict, *, run_id: int, previous_status: str, state: dict) -> dict:
    return {
        "watermark": "llnzfr",
        "tool": "journeywatch",
        "version": __version__,
        "event": state.get("event"),
        "created_at": result["finished_at"],
        "check": {
            "name": check["name"],
            "description": check.get("description", ""),
            "tags": list(check.get("tags", [])),
        },
        "state": {
            "status": state["status"],
            "previous_status": previous_status,
            "status_since": state["status_since"],
            "consecutive_failures": state["consecutive_failures"],
            "consecutive_successes": state["consecutive_successes"],
        },
        "run": {
            "id": run_id,
            "ok": result["ok"],
            "started_at": result["started_at"],
            "finished_at": result["finished_at"],
            "duration_ms": result["duration_ms"],
            "failed_step": result["failed_step"],
            "error": result["error"],
        },
        "steps": [
            {
                "id": step["id"],
                "ok": step["ok"],
                "skipped": step.get("skipped", False),
                "status_code": step.get("status_code"),
                "duration_ms": step.get("duration_ms"),
                "error": step.get("error"),
            }
            for step in result["steps"]
        ],
    }


def sign_payload(secret: str, timestamp: int | str, body: bytes) -> str:
    message = f"{timestamp}.".encode("utf-8") + body
    digest = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return "sha256=" + digest


def resolve_webhook(webhook_config: dict | None, environ: dict[str, str]) -> tuple[str, str, float]:
    if not webhook_config:
        raise AlertConfigError("webhook is not configured")
    secrets: set[str] = set()
    try:
        url = interpolate_text(webhook_config["url"], {}, environ, secrets)
    except InterpolationError as exc:
        raise AlertConfigError(f"webhook URL cannot be resolved: {exc}") from exc
    if not url.startswith(("http://", "https://")):
        raise AlertConfigError("webhook URL must be absolute http:// or https://")
    secret_env = webhook_config["secret_env"]
    secret = environ.get(secret_env)
    if not secret:
        raise AlertConfigError(f"webhook secret environment variable {secret_env} is not set")
    return url, str(secret), float(webhook_config.get("timeout_seconds", 5.0))


def deliver_webhook(payload_json: str, webhook_config: dict | None, environ: dict[str, str], *, event: str, timestamp: int | None = None) -> tuple[bool, str | None]:
    """POST one signed payload. Returns (delivered, sanitized_error)."""
    try:
        url, secret, timeout = resolve_webhook(webhook_config, environ)
    except AlertConfigError as exc:
        return False, str(exc)
    body = payload_json.encode("utf-8")
    ts = int(time.time() if timestamp is None else timestamp)
    signature = sign_payload(secret, ts, body)
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": f"journeywatch/{__version__}",
        SIGNATURE_HEADER: signature,
        EVENT_HEADER: str(event),
        TIMESTAMP_HEADER: str(ts),
    }
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            code = int(response.status)
            response.read(1024)
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        exc.close()
        return False, f"webhook returned HTTP {code}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None) or type(exc).__name__
        text = str(reason)
        for value in (secret, url):
            if value and len(value) >= 4:
                text = text.replace(value, "[REDACTED]")
        return False, f"webhook request failed: {text[:200]}"
    if 200 <= code < 300:
        return True, None
    return False, f"webhook returned HTTP {code}"


def dispatch_pending(store, webhook_config: dict | None, environ: dict[str, str]) -> list[dict]:
    """Attempt delivery of every pending alert, recording attempts."""
    if not webhook_config:
        return []
    results: list[dict] = []
    for alert in store.pending_alerts():
        ok, error = deliver_webhook(alert["payload_json"], webhook_config, environ, event=alert["event"])
        store.record_alert_attempt(alert["id"], ok, error, utc_now_iso())
        results.append({"id": alert["id"], "check": alert["check"], "event": alert["event"], "delivered": ok, "error": error})
    return results
