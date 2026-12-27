"""HTTP journey execution engine: interpolation, chaining, assertions, extraction."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__
from .jsonpath import get_path, matches_type
from .util import utc_now_iso

MAX_RESPONSE_BYTES = 1_048_576
MAX_EXTRACT_LENGTH = 4096
USER_AGENT = f"journeywatch/{__version__} (+https://github.com/llnzfr/journeywatch)"
_TOKEN_RE = re.compile(
    r"\{\{\s*(?P<var>[A-Za-z_][A-Za-z0-9_]*)\s*\}\}"
    r"|\$\{(?P<env>[A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}"
)
_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class JourneyVariables(dict):
    """Static variables plus extracted values; only static values may hold ${ENV} references."""

    def __init__(self, values):
        super().__init__(values)
        self.static_names = set(values)


class InterpolationError(ValueError):
    pass


class ExtractionError(ValueError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect())


def sanitize_text(text, secrets) -> str:
    if text is None:
        return ""
    out = str(text)
    for secret in sorted({s for s in secrets if isinstance(s, str) and len(s) >= 3}, key=len, reverse=True):
        out = out.replace(secret, "[REDACTED]")
    if len(out) > 1200:
        out = out[:1197] + "..."
    return out


def _env_value(name: str, default, environ: dict[str, str], secrets: set[str]) -> str:
    if name in environ:
        value = str(environ[name])
        if len(value) >= 3:
            secrets.add(value)
        return value
    if default is not None:
        return default
    raise InterpolationError(f"environment variable {name} is not set")


def interpolate_text(text: str, variables: dict[str, str], environ: dict[str, str], secrets: set[str]) -> str:
    """Expand {{var}} and ${ENV}/${ENV:-default} in one pass; replacements are never rescanned.

    Static variable values may contain ${ENV} defaults (resolved once on first use).
    Extracted values are treated as opaque data and never trigger a second expansion.
    """
    if not isinstance(text, str):
        text = str(text)

    def repl(match: re.Match) -> str:
        name = match.group("var")
        if name is not None:
            if name not in variables:
                raise InterpolationError(f"unknown variable '{name}'")
            value = str(variables[name])
            static_names = getattr(variables, "static_names", None)
            if static_names is not None and name in static_names:
                static_names.discard(name)
                value = _ENV_RE.sub(
                    lambda m: _env_value(m.group(1), m.group(2), environ, secrets), value
                )
                variables[name] = value
            if len(value) >= 4:
                secrets.add(value)
            return value
        return _env_value(match.group("env"), match.group(3), environ, secrets)

    return _TOKEN_RE.sub(repl, text)


def interpolate_json(value, variables, environ, secrets):
    if isinstance(value, str):
        return interpolate_text(value, variables, environ, secrets)
    if isinstance(value, list):
        return [interpolate_json(item, variables, environ, secrets) for item in value]
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            new_key = interpolate_text(key, variables, environ, secrets) if isinstance(key, str) else key
            out[new_key] = interpolate_json(item, variables, environ, secrets)
        return out
    return value


def _check_header_value(value: str, label: str) -> str:
    if any(ord(ch) < 32 and ch != "\t" or ord(ch) == 127 for ch in value):
        raise InterpolationError(f"{label} contains forbidden control characters")
    if "\r" in value or "\n" in value:
        raise InterpolationError(f"{label} contains a forbidden newline")
    try:
        value.encode("latin-1")
    except UnicodeEncodeError as exc:
        raise InterpolationError(f"{label} contains characters that cannot be sent in an HTTP header") from exc
    return value


def build_url(step: dict, variables, environ, secrets) -> str:
    url = interpolate_text(step["url"], variables, environ, secrets)
    if not url or any(ord(ch) < 32 or ord(ch) == 127 for ch in url) or any(ch.isspace() for ch in url):
        raise InterpolationError("resolved URL contains whitespace or control characters")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise InterpolationError("resolved URL must be absolute http:// or https://")
    if step["query"]:
        pairs = []
        for key, value in step["query"].items():
            k = interpolate_text(key, variables, environ, secrets)
            v = interpolate_text(value, variables, environ, secrets)
            pairs.append((k, v))
        encoded = urllib.parse.urlencode(pairs)
        url = f"{url}{'&' if '?' in url else '?'}{encoded}"
    return url


def build_headers(step: dict, variables, environ, secrets) -> dict[str, str]:
    headers: dict[str, str] = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    for key, template in step["headers"].items():
        value = interpolate_text(template, variables, environ, secrets)
        _check_header_value(value, f"header {key}")
        # Replace defaults that share the same case-insensitive name.
        for existing in list(headers):
            if existing.lower() == key.lower():
                del headers[existing]
        headers[key] = value
    return headers


def _extract_to_text(value) -> str:
    if value is None:
        raise ExtractionError("extracted value is null")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    raise ExtractionError("extracted value has an unsupported type")


def _base_result(step: dict, *, ok: bool, status_code, duration_ms: float, error, response_bytes, extracted=None, skipped=False) -> dict:
    return {
        "id": step["id"],
        "name": step["name"],
        "method": step["method"],
        "url_template": step["url"],
        "ok": bool(ok),
        "skipped": bool(skipped),
        "status_code": status_code,
        "duration_ms": round(float(duration_ms), 1),
        "error": error,
        "response_bytes": response_bytes,
        "extracted": list(extracted or []),
    }


def _skipped_result(step: dict) -> dict:
    return _base_result(step, ok=False, status_code=None, duration_ms=0.0, error=None, response_bytes=None, skipped=True)


def _decode_body(raw: bytes, headers) -> str:
    charset = None
    if headers is not None and hasattr(headers, "get_content_charset"):
        try:
            charset = headers.get_content_charset()
        except Exception:
            charset = None
    try:
        return raw.decode(charset or "utf-8", errors="replace")
    except (LookupError, UnicodeError):
        return raw.decode("utf-8", errors="replace")


def execute_step(step: dict, variables: dict[str, str], environ: dict[str, str], secrets: set[str], timeout_seconds: float, follow_redirects: bool) -> dict:
    started = time.perf_counter()
    status_code = None
    response_bytes = None
    try:
        url = build_url(step, variables, environ, secrets)
        headers = build_headers(step, variables, environ, secrets)
        data = None
        if step.get("has_json"):
            payload = interpolate_json(step["json"], variables, environ, secrets)
            data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if not any(key.lower() == "content-type" for key in headers):
                headers["Content-Type"] = "application/json"
        elif step["body"] is not None:
            data = interpolate_text(step["body"], variables, environ, secrets).encode("utf-8")
            if not any(key.lower() == "content-type" for key in headers):
                headers["Content-Type"] = "text/plain; charset=utf-8"
        request = urllib.request.Request(url, data=data, headers=headers, method=step["method"])
    except InterpolationError as exc:
        duration_ms = (time.perf_counter() - started) * 1000.0
        return _base_result(step, ok=False, status_code=None, duration_ms=duration_ms, error=sanitize_text(f"request setup failed: {exc}", secrets), response_bytes=None)
    except (ValueError, UnicodeEncodeError) as exc:
        duration_ms = (time.perf_counter() - started) * 1000.0
        return _base_result(step, ok=False, status_code=None, duration_ms=duration_ms, error=sanitize_text(f"request setup failed: {type(exc).__name__}", secrets), response_bytes=None)

    opener = urllib.request.build_opener() if follow_redirects else _NO_REDIRECT_OPENER
    raw = b""
    response_headers = None
    try:
        try:
            with opener.open(request, timeout=timeout_seconds) as response:
                status_code = int(response.status)
                response_headers = response.headers
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as err:
            status_code = int(err.code)
            response_headers = err.headers
            try:
                raw = err.read(MAX_RESPONSE_BYTES + 1)
            finally:
                err.close()
    except (urllib.error.URLError, TimeoutError, OSError, UnicodeEncodeError, ValueError) as exc:
        duration_ms = (time.perf_counter() - started) * 1000.0
        reason = getattr(exc, "reason", None) or f"{type(exc).__name__}"
        return _base_result(step, ok=False, status_code=status_code, duration_ms=duration_ms, error=sanitize_text(f"request failed: {reason}", secrets), response_bytes=None, extracted=[])

    if len(raw) > MAX_RESPONSE_BYTES:
        raw = raw[:MAX_RESPONSE_BYTES]
    response_bytes = len(raw)
    duration_ms = (time.perf_counter() - started) * 1000.0
    body_text = _decode_body(raw, response_headers)
    expect = step["expect"]
    failures: list[str] = []

    if status_code not in expect["status"]:
        failures.append(f"status {status_code} not in allowed {expect['status']}")
    if expect["max_duration_ms"] is not None and duration_ms > expect["max_duration_ms"]:
        failures.append(f"duration {duration_ms:.1f}ms exceeds {expect['max_duration_ms']}ms")
    for needle in expect["body_contains"]:
        try:
            wanted = interpolate_text(needle, variables, environ, secrets)
        except InterpolationError as exc:
            failures.append(f"body_contains setup failed: {exc}")
            continue
        if wanted not in body_text:
            failures.append("body does not contain expected text")
    for pattern in expect["body_regex"]:
        try:
            resolved = interpolate_text(pattern, variables, environ, secrets)
        except InterpolationError as exc:
            failures.append(f"body_regex setup failed: {exc}")
            continue
        try:
            if re.search(resolved, body_text) is None:
                failures.append("body does not match expected regex")
        except re.error:
            failures.append("body_regex produced an invalid pattern after interpolation")
    missing = object()
    json_doc = None
    json_loaded = False
    if expect["json_path"]:
        try:
            json_doc = json.loads(body_text)
            json_loaded = True
        except (json.JSONDecodeError, ValueError):
            failures.append("response body is not valid JSON")
    if json_loaded:
        for rule in expect["json_path"]:
            exists, value = get_path(json_doc, rule["path"])
            path = rule["path"]
            if "exists" in rule and exists != rule["exists"]:
                failures.append(f"JSON path {path}: exists={str(exists).lower()}, expected {str(rule['exists']).lower()}")
            if "equals" in rule:
                try:
                    expected = interpolate_json(rule["equals"], variables, environ, secrets)
                except InterpolationError as exc:
                    failures.append(f"JSON path {path}: equals setup failed: {exc}")
                    expected = missing
                if expected is not missing and (not exists or value != expected):
                    failures.append(f"JSON path {path} does not equal the expected value")
            if "not_equals" in rule:
                try:
                    forbidden = interpolate_json(rule["not_equals"], variables, environ, secrets)
                except InterpolationError as exc:
                    failures.append(f"JSON path {path}: not_equals setup failed: {exc}")
                    forbidden = missing
                if exists and forbidden is not missing and value == forbidden:
                    failures.append(f"JSON path {path} equals a forbidden value")
            if "type" in rule and (not exists or not matches_type(value, rule["type"])):
                failures.append(f"JSON path {path} does not have type {rule['type']}")
    if failures:
        summary = "; ".join(failures[:8])
        if len(failures) > 8:
            summary += f" (+{len(failures) - 8} more)"
        return _base_result(step, ok=False, status_code=status_code, duration_ms=duration_ms, error=sanitize_text(summary, secrets), response_bytes=response_bytes, extracted=[])

    extracted_names: list[str] = []
    for item in step["extract"]:
        try:
            source = item["from"]
            if source == "json_path":
                if not json_loaded:
                    try:
                        json_doc = json.loads(body_text)
                        json_loaded = True
                    except (json.JSONDecodeError, ValueError) as exc:
                        raise ExtractionError("response body is not valid JSON") from exc
                exists, value = get_path(json_doc, item["path"])
                if not exists:
                    raise ExtractionError(f"JSON path not found: {item['path']}")
                text = _extract_to_text(value)
            elif source == "header":
                value = response_headers.get(item["header"]) if response_headers is not None else None
                if value is None:
                    raise ExtractionError(f"response header not found: {item['header']}")
                text = value
            elif source == "regex":
                match = re.search(item["pattern"], body_text)
                if match is None:
                    raise ExtractionError("response body did not match the extraction regex")
                text = match.group(item["group"])
                if text is None:
                    raise ExtractionError("regex group did not capture a value")
            elif source == "status":
                text = str(status_code)
            else:  # body
                text = body_text
            if len(text) > MAX_EXTRACT_LENGTH:
                raise ExtractionError(f"extracted value for '{item['name']}' is too long (max {MAX_EXTRACT_LENGTH} characters)")
            variables[item["name"]] = text
            extracted_names.append(item["name"])
            if len(text) >= 4:
                secrets.add(text)
        except ExtractionError as exc:
            return _base_result(
                step, ok=False, status_code=status_code, duration_ms=duration_ms,
                error=sanitize_text(f"extraction failed: {exc}", secrets), response_bytes=response_bytes, extracted=extracted_names,
            )
    return _base_result(step, ok=True, status_code=status_code, duration_ms=duration_ms, error=None, response_bytes=response_bytes, extracted=extracted_names)


def execute_journey(check: dict, environ: dict[str, str] | None = None) -> dict:
    env = dict(os.environ if environ is None else environ)
    variables: dict[str, str] = JourneyVariables({str(k): str(v) for k, v in check.get("variables", {}).items()})
    secrets: set[str] = set()
    started_at = utc_now_iso()
    started = time.perf_counter()
    steps_out: list[dict] = []
    failed = False
    failed_step = None
    first_error = None
    for step in check["steps"]:
        if failed and not step["always_run"]:
            steps_out.append(_skipped_result(step))
            continue
        result = execute_step(
            step, variables, env, secrets,
            timeout_seconds=float(check["timeout_seconds"]),
            follow_redirects=bool(check.get("follow_redirects", False)),
        )
        steps_out.append(result)
        if not result["ok"]:
            if not failed:
                failed_step = step["id"]
                first_error = result["error"]
            failed = True
    finished_at = utc_now_iso()
    duration_ms = round((time.perf_counter() - started) * 1000.0, 1)
    return {
        "watermark": "llnzfr",
        "tool": "journeywatch",
        "version": __version__,
        "check": check["name"],
        "ok": not failed,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_ms": duration_ms,
        "failed_step": failed_step,
        "error": first_error,
        "steps": steps_out,
        "tags": list(check.get("tags", [])),
    }
