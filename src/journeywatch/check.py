"""Journey check schema, YAML/JSON loading and strict validation."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

from . import yamlio
from .jsonpath import JsonPathError, parse_path
from .util import digest_json

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
JSON_TYPES = ("string", "integer", "number", "boolean", "array", "object", "null")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
STEP_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,39}$")
HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_NESTED_QUANTIFIER_RE = re.compile(r"\([^()]*[+*][^()]*\)\s*(?:[+*]|\{\d*,?\d*\})")


class CheckError(ValueError):
    """Invalid check definition."""


def _scalar_text(value, label: str, *, max_len: int = 2000, allow_newlines: bool = False) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise CheckError(f"{label} must be finite")
        return str(value)
    if not isinstance(value, str):
        raise CheckError(f"{label} must be a string or scalar")
    if len(value) > max_len:
        raise CheckError(f"{label} is too long (max {max_len} characters)")
    if "\x00" in value or (not allow_newlines and any(ord(ch) < 32 for ch in value)):
        raise CheckError(f"{label} contains control characters")
    return value


def _positive_number(value, label: str, *, minimum: float, maximum: float, integer: bool = False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CheckError(f"{label} must be a number")
    if not math.isfinite(float(value)):
        raise CheckError(f"{label} must be finite")
    if integer and not isinstance(value, int):
        raise CheckError(f"{label} must be an integer")
    if float(value) < minimum or float(value) > maximum:
        raise CheckError(f"{label} must be between {minimum} and {maximum}")
    return int(value) if integer else float(value)


def _string_list(value, label: str, *, max_items: int = 20, max_len: int = 1000) -> list[str]:
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, list):
        items = value
    else:
        raise CheckError(f"{label} must be a string or list of strings")
    if len(items) > max_items:
        raise CheckError(f"{label} may contain at most {max_items} entries")
    out: list[str] = []
    for idx, item in enumerate(items):
        if not isinstance(item, str) or not item:
            raise CheckError(f"{label}[{idx}] must be a non-empty string")
        if len(item) > max_len:
            raise CheckError(f"{label}[{idx}] is too long (max {max_len} characters)")
        if "\x00" in item or "\r" in item:
            raise CheckError(f"{label}[{idx}] contains forbidden control characters")
        out.append(item)
    return out


def _normalize_expect(raw) -> dict:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise CheckError("expect must be an object")
    allowed = {"status", "max_duration_ms", "body_contains", "body_regex", "json_path"}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise CheckError(f"unknown expect field(s): {', '.join(unknown)}")
    if "status" in raw:
        status_raw = raw["status"]
        if isinstance(status_raw, int) and not isinstance(status_raw, bool):
            statuses = [status_raw]
        elif isinstance(status_raw, list) and status_raw:
            statuses = status_raw
        else:
            raise CheckError("expect.status must be an HTTP status integer or a non-empty list of integers")
        clean: list[int] = []
        for value in statuses:
            if not isinstance(value, int) or isinstance(value, bool) or not (100 <= value <= 599):
                raise CheckError("expect.status values must be integers between 100 and 599")
            if value not in clean:
                clean.append(value)
        status_list = sorted(clean)
    else:
        status_list = list(range(200, 300))
    max_duration = None
    if raw.get("max_duration_ms") is not None:
        max_duration = _positive_number(raw["max_duration_ms"], "expect.max_duration_ms", minimum=0.1, maximum=600000)
    body_contains = _string_list(raw.get("body_contains", []), "expect.body_contains") if "body_contains" in raw else []
    body_regex: list[str] = []
    if "body_regex" in raw:
        for idx, pattern in enumerate(_string_list(raw["body_regex"], "expect.body_regex", max_items=20, max_len=500)):
            if _NESTED_QUANTIFIER_RE.search(pattern):
                raise CheckError(f"expect.body_regex[{idx}] looks vulnerable to catastrophic backtracking")
            try:
                re.compile(pattern)
            except re.error as exc:
                raise CheckError(f"expect.body_regex[{idx}] does not compile: {exc}") from exc
            body_regex.append(pattern)
    json_rules: list[dict] = []
    if "json_path" in raw:
        rules_raw = raw["json_path"]
        if isinstance(rules_raw, dict):
            rules_raw = [rules_raw]
        if not isinstance(rules_raw, list) or not rules_raw:
            raise CheckError("expect.json_path must be an object or non-empty list of objects")
        if len(rules_raw) > 30:
            raise CheckError("expect.json_path may contain at most 30 rules")
        for idx, rule in enumerate(rules_raw):
            if not isinstance(rule, dict):
                raise CheckError(f"expect.json_path[{idx}] must be an object")
            allowed_rule = {"path", "exists", "equals", "not_equals", "type"}
            unknown = sorted(set(rule) - allowed_rule)
            if unknown:
                raise CheckError(f"expect.json_path[{idx}] has unknown field(s): {', '.join(unknown)}")
            path = rule.get("path")
            if not isinstance(path, str) or not path:
                raise CheckError(f"expect.json_path[{idx}].path must be a non-empty string")
            try:
                parse_path(path)
            except JsonPathError as exc:
                raise CheckError(f"expect.json_path[{idx}].path: {exc}") from exc
            normalized = {"path": path}
            has_assertion = False
            if "exists" in rule:
                if not isinstance(rule["exists"], bool):
                    raise CheckError(f"expect.json_path[{idx}].exists must be true or false")
                normalized["exists"] = rule["exists"]
                has_assertion = True
            if "type" in rule:
                if rule["type"] not in JSON_TYPES:
                    raise CheckError(f"expect.json_path[{idx}].type must be one of {', '.join(JSON_TYPES)}")
                normalized["type"] = rule["type"]
                has_assertion = True
            if "equals" in rule:
                normalized["equals"] = rule["equals"]
                has_assertion = True
            if "not_equals" in rule:
                normalized["not_equals"] = rule["not_equals"]
                has_assertion = True
            if not has_assertion:
                raise CheckError(f"expect.json_path[{idx}] needs at least one of exists, equals, not_equals or type")
            json_rules.append(normalized)
    return {
        "status": status_list,
        "max_duration_ms": max_duration,
        "body_contains": body_contains,
        "body_regex": body_regex,
        "json_path": json_rules,
    }


def _normalize_extract(raw) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise CheckError("extract must be a list")
    if len(raw) > 20:
        raise CheckError("extract may contain at most 20 entries")
    out: list[dict] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise CheckError(f"extract[{idx}] must be an object")
        allowed = {"name", "from", "path", "header", "pattern", "group"}
        unknown = sorted(set(item) - allowed)
        if unknown:
            raise CheckError(f"extract[{idx}] has unknown field(s): {', '.join(unknown)}")
        name = item.get("name")
        if not isinstance(name, str) or not VAR_RE.match(name):
            raise CheckError(f"extract[{idx}].name must match {VAR_RE.pattern}")
        if name in seen:
            raise CheckError(f"duplicate extract variable name: {name}")
        seen.add(name)
        source = item.get("from")
        if source not in ("json_path", "header", "regex", "status", "body"):
            raise CheckError(f"extract[{idx}].from must be json_path, header, regex, status or body")
        normalized: dict = {"name": name, "from": source}
        if source == "json_path":
            if set(item) - {"name", "from", "path"}:
                raise CheckError(f"extract[{idx}] only accepts name, from and path for json_path")
            path = item.get("path")
            if not isinstance(path, str) or not path:
                raise CheckError(f"extract[{idx}].path must be a non-empty string")
            try:
                parse_path(path)
            except JsonPathError as exc:
                raise CheckError(f"extract[{idx}].path: {exc}") from exc
            normalized["path"] = path
        elif source == "header":
            if set(item) - {"name", "from", "header"}:
                raise CheckError(f"extract[{idx}] only accepts name, from and header for header extraction")
            header = item.get("header")
            if not isinstance(header, str) or not HEADER_NAME_RE.match(header):
                raise CheckError(f"extract[{idx}].header must be a valid header name")
            normalized["header"] = header
        elif source == "regex":
            if set(item) - {"name", "from", "pattern", "group"}:
                raise CheckError(f"extract[{idx}] only accepts name, from, pattern and group for regex extraction")
            pattern = item.get("pattern")
            if not isinstance(pattern, str) or not pattern or len(pattern) > 500:
                raise CheckError(f"extract[{idx}].pattern must be a non-empty string (max 500 characters)")
            if "\x00" in pattern or "\n" in pattern:
                raise CheckError(f"extract[{idx}].pattern cannot contain NUL or newlines")
            if _NESTED_QUANTIFIER_RE.search(pattern):
                raise CheckError(f"extract[{idx}].pattern looks vulnerable to catastrophic backtracking")
            try:
                compiled = re.compile(pattern)
            except re.error as exc:
                raise CheckError(f"extract[{idx}].pattern does not compile: {exc}") from exc
            default_group = 1 if compiled.groups >= 1 else 0
            group = item.get("group", default_group)
            if not isinstance(group, int) or isinstance(group, bool) or not (0 <= group <= compiled.groups):
                raise CheckError(f"extract[{idx}].group must be an integer between 0 and {compiled.groups}")
            normalized["pattern"] = pattern
            normalized["group"] = group
        else:
            if set(item) - {"name", "from"}:
                raise CheckError(f"extract[{idx}] only accepts name and from for {source} extraction")
        out.append(normalized)
    return out


def _normalize_step(raw, idx: int) -> dict:
    if not isinstance(raw, dict):
        raise CheckError(f"steps[{idx}] must be an object")
    allowed = {"id", "name", "method", "url", "headers", "query", "json", "body", "expect", "extract", "always_run"}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise CheckError(f"steps[{idx}] has unknown field(s): {', '.join(unknown)}")
    step_id = raw.get("id")
    if not isinstance(step_id, str) or not STEP_ID_RE.match(step_id):
        raise CheckError(f"steps[{idx}].id must match {STEP_ID_RE.pattern}")
    name = raw.get("name", step_id)
    if not isinstance(name, str) or not name.strip() or len(name) > 100 or any(ord(ch) < 32 for ch in name):
        raise CheckError(f"steps[{idx}].name must be 1-100 printable characters")
    method = raw.get("method", "GET")
    if not isinstance(method, str) or method.upper() not in METHODS:
        raise CheckError(f"steps[{idx}].method must be one of {', '.join(METHODS)}")
    method = method.upper()
    url = raw.get("url")
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise CheckError(f"steps[{idx}].url must be a non-empty string (max 2048 characters)")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url) or any(ch.isspace() for ch in url):
        raise CheckError(f"steps[{idx}].url cannot contain whitespace or control characters")
    if "{{" not in url and "${" not in url and not re.match(r"^https?://", url, re.I):
        raise CheckError(f"steps[{idx}].url must be absolute http(s) or start with a variable placeholder")

    headers_raw = raw.get("headers", {})
    if headers_raw is None:
        headers_raw = {}
    if not isinstance(headers_raw, dict) or len(headers_raw) > 30:
        raise CheckError(f"steps[{idx}].headers must be an object with at most 30 entries")
    headers: dict[str, str] = {}
    seen_headers: set[str] = set()
    for key, value in headers_raw.items():
        if not isinstance(key, str) or not HEADER_NAME_RE.match(key):
            raise CheckError(f"steps[{idx}].headers has an invalid header name")
        if key.lower() in seen_headers:
            raise CheckError(f"steps[{idx}].headers has duplicate header name (case-insensitive): {key}")
        seen_headers.add(key.lower())
        text = _scalar_text(value, f"steps[{idx}].headers[{key}]", max_len=2000)
        if "\r" in text or "\n" in text:
            raise CheckError(f"steps[{idx}].headers[{key}] cannot contain newlines")
        headers[key] = text

    query_raw = raw.get("query", {})
    if query_raw is None:
        query_raw = {}
    if not isinstance(query_raw, dict) or len(query_raw) > 30:
        raise CheckError(f"steps[{idx}].query must be an object with at most 30 entries")
    query: dict[str, str] = {}
    for key, value in query_raw.items():
        if not isinstance(key, str) or not key or len(key) > 128 or any(ord(ch) < 32 for ch in key):
            raise CheckError(f"steps[{idx}].query has an invalid key")
        query[key] = _scalar_text(value, f"steps[{idx}].query[{key}]", max_len=2000)

    has_json = "json" in raw
    body = raw.get("body")
    if body is not None:
        body = _scalar_text(body, f"steps[{idx}].body", max_len=200000, allow_newlines=True) if not isinstance(body, str) else body
        if not isinstance(body, str) or len(body) > 200000:
            raise CheckError(f"steps[{idx}].body must be a string of at most 200000 characters")
    if has_json and body is not None:
        raise CheckError(f"steps[{idx}] cannot set both json and body")
    if method == "HEAD" and (has_json or body is not None):
        raise CheckError(f"steps[{idx}] HEAD request cannot have a json or body payload")
    if has_json:
        try:
            serialized = json.dumps(raw["json"], ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise CheckError(f"steps[{idx}].json is not JSON-serializable") from exc
        if len(serialized) > 200000:
            raise CheckError(f"steps[{idx}].json is too large (max 200000 characters serialized)")

    expect = _normalize_expect(raw.get("expect"))
    extract = _normalize_extract(raw.get("extract"))
    always_run = raw.get("always_run", False)
    if not isinstance(always_run, bool):
        raise CheckError(f"steps[{idx}].always_run must be true or false")
    return {
        "id": step_id,
        "name": name,
        "method": method,
        "url": url,
        "headers": headers,
        "query": query,
        "json": raw.get("json") if has_json else None,
        "has_json": has_json,
        "body": body,
        "expect": expect,
        "extract": extract,
        "always_run": always_run,
    }


def normalize_check(data) -> dict:
    if not isinstance(data, dict):
        raise CheckError("check must be a mapping/object")
    allowed = {
        "version", "name", "description", "interval_seconds", "timeout_seconds",
        "failure_threshold", "success_threshold", "tags", "variables", "follow_redirects", "steps",
    }
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise CheckError(f"unknown check field(s): {', '.join(unknown)}")
    if data.get("version") != 1 or isinstance(data.get("version"), bool):
        raise CheckError("version must be 1")
    name = data.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise CheckError(f"name must match {NAME_RE.pattern}")
    description = data.get("description", "")
    if not isinstance(description, str) or len(description) > 500 or any(ord(ch) < 32 and ch not in "\n\t" for ch in description):
        raise CheckError("description must be a string of at most 500 characters")
    interval = _positive_number(data.get("interval_seconds", 60), "interval_seconds", minimum=0.1, maximum=86400)
    timeout = _positive_number(data.get("timeout_seconds", 10), "timeout_seconds", minimum=0.05, maximum=60)
    follow = data.get("follow_redirects", False)
    if not isinstance(follow, bool):
        raise CheckError("follow_redirects must be true or false")
    failure_threshold = _positive_number(data.get("failure_threshold", 2), "failure_threshold", minimum=1, maximum=20, integer=True)
    success_threshold = _positive_number(data.get("success_threshold", 1), "success_threshold", minimum=1, maximum=20, integer=True)

    tags_raw = data.get("tags", [])
    if not isinstance(tags_raw, list) or len(tags_raw) > 10:
        raise CheckError("tags must be a list of at most 10 strings")
    tags: list[str] = []
    for idx, tag in enumerate(tags_raw):
        if not isinstance(tag, str) or not tag.strip() or len(tag) > 32 or any(ord(ch) < 32 for ch in tag):
            raise CheckError(f"tags[{idx}] must be 1-32 printable characters")
        if tag not in tags:
            tags.append(tag)

    variables_raw = data.get("variables", {})
    if variables_raw is None:
        variables_raw = {}
    if not isinstance(variables_raw, dict) or len(variables_raw) > 50:
        raise CheckError("variables must be an object with at most 50 entries")
    variables: dict[str, str] = {}
    for key, value in variables_raw.items():
        if not isinstance(key, str) or not VAR_RE.match(key):
            raise CheckError(f"variables has an invalid name: {key!r}")
        if value is None or isinstance(value, (dict, list)):
            raise CheckError(f"variables.{key} must be a string, number or boolean")
        variables[key] = _scalar_text(value, f"variables.{key}", max_len=1000, allow_newlines=False)

    steps_raw = data.get("steps")
    if not isinstance(steps_raw, list) or not steps_raw:
        raise CheckError("steps must be a non-empty list")
    if len(steps_raw) > 50:
        raise CheckError("steps may contain at most 50 entries")
    steps: list[dict] = []
    seen_ids: set[str] = set()
    for idx, raw in enumerate(steps_raw):
        step = _normalize_step(raw, idx)
        if step["id"] in seen_ids:
            raise CheckError(f"duplicate step id: {step['id']}")
        seen_ids.add(step["id"])
        for extract in step["extract"]:
            if extract["name"] in variables:
                raise CheckError(f"extracted variable '{extract['name']}' would shadow a static variable in variables")
        steps.append(step)

    return {
        "version": 1,
        "name": name,
        "description": description,
        "interval_seconds": interval,
        "timeout_seconds": timeout,
        "follow_redirects": follow,
        "failure_threshold": failure_threshold,
        "success_threshold": success_threshold,
        "tags": tags,
        "variables": variables,
        "steps": steps,
    }


def check_digest(check: dict) -> str:
    return digest_json(check)


def raw_load(text: str):
    stripped = text.lstrip("\ufeff \t\r\n")
    if stripped.startswith("{"):
        return json.loads(stripped)
    return yamlio.loads(text)


def load_check_file(path: str | Path) -> dict:
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8-sig")
    except FileNotFoundError as exc:
        raise CheckError(f"check file not found: {p}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise CheckError(f"cannot read check file {p}: {exc}") from exc
    try:
        data = raw_load(text)
    except (json.JSONDecodeError, yamlio.YamlError, ValueError) as exc:
        raise CheckError(f"cannot parse check file {p.name}: {exc}") from exc
    return normalize_check(data)


def load_check_dir(directory: str | Path) -> dict:
    root = Path(directory)
    if not root.exists():
        raise FileNotFoundError(f"checks directory not found: {root}")
    if not root.is_dir():
        raise NotADirectoryError(f"checks path is not a directory: {root}")
    checks: list[dict] = []
    by_name: dict[str, dict] = {}
    files: dict[str, str] = {}
    errors: list[dict] = []
    for path in sorted(root.iterdir(), key=lambda p: p.name):
        if not path.is_file() or path.name.startswith(".") or path.suffix.lower() not in (".json", ".yaml", ".yml"):
            continue
        try:
            check = load_check_file(path)
        except CheckError as exc:
            errors.append({"file": path.name, "error": str(exc)})
            continue
        if check["name"] in by_name:
            errors.append({"file": path.name, "error": f"duplicate check name '{check['name']}' (already defined in {Path(files[check['name']]).name})"})
            continue
        checks.append(check)
        by_name[check["name"]] = check
        files[check["name"]] = str(path)
    return {"checks": checks, "by_name": by_name, "files": files, "errors": errors, "directory": str(root)}
