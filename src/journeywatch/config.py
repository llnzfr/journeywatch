"""Server configuration and local .env-file loading."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ConfigError(ValueError):
    pass


DEFAULT_CONFIG = {
    "database": "journeywatch.db",
    "host": "127.0.0.1",
    "port": 8765,
    "jitter_fraction": 0.1,
    "max_workers": 4,
    "reload_seconds": 5.0,
    "retention_days": 30,
    "webhook": None,
}


def _num(value, label, minimum, maximum, *, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{label} must be a number")
    if integer and not isinstance(value, int):
        raise ConfigError(f"{label} must be an integer")
    if float(value) < minimum or float(value) > maximum:
        raise ConfigError(f"{label} must be between {minimum} and {maximum}")
    return int(value) if integer else float(value)


def _normalize_webhook(raw):
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("webhook must be an object or null")
    allowed = {"url", "secret_env", "timeout_seconds"}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ConfigError(f"unknown webhook field(s): {', '.join(unknown)}")
    url = raw.get("url")
    if not isinstance(url, str) or not url or len(url) > 2048 or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ConfigError("webhook.url must be a non-empty string of at most 2048 characters without control characters")
    if "${" not in url and not re.match(r"^https?://", url, re.I):
        raise ConfigError("webhook.url must be absolute http(s) or contain an environment placeholder")
    secret_env = raw.get("secret_env")
    if not isinstance(secret_env, str) or not ENV_NAME_RE.match(secret_env):
        raise ConfigError("webhook.secret_env must be an environment variable name (the HMAC secret is read from the environment)")
    timeout = _num(raw.get("timeout_seconds", 5.0), "webhook.timeout_seconds", 0.1, 30)
    return {"url": url, "secret_env": secret_env, "timeout_seconds": timeout}


def normalize_config(data: dict, *, base_dir: str | Path | None = None) -> dict:
    if not isinstance(data, dict):
        raise ConfigError("config must be a JSON object")
    allowed = set(DEFAULT_CONFIG)
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ConfigError(f"unknown config field(s): {', '.join(unknown)}")
    merged = dict(DEFAULT_CONFIG)
    merged.update(data)
    database = merged["database"]
    if not isinstance(database, str) or not database or any(ord(ch) < 32 for ch in database):
        raise ConfigError("database must be a non-empty path string")
    db_path = Path(database).expanduser()
    if not db_path.is_absolute() and base_dir is not None:
        db_path = Path(base_dir) / db_path
    host = merged["host"]
    if not isinstance(host, str) or not host or any(ord(ch) < 32 for ch in host):
        raise ConfigError("host must be a non-empty string")
    port = _num(merged["port"], "port", 1, 65535, integer=True)
    jitter = _num(merged["jitter_fraction"], "jitter_fraction", 0.0, 0.5)
    workers = _num(merged["max_workers"], "max_workers", 1, 16, integer=True)
    reload_seconds = _num(merged["reload_seconds"], "reload_seconds", 0.2, 3600)
    retention_days = _num(merged["retention_days"], "retention_days", 1, 3650, integer=True)
    webhook = _normalize_webhook(merged.get("webhook"))
    return {
        "database": str(db_path),
        "host": host,
        "port": port,
        "jitter_fraction": jitter,
        "max_workers": workers,
        "reload_seconds": reload_seconds,
        "retention_days": retention_days,
        "webhook": webhook,
    }


def load_config(path: str | Path | None = None) -> dict:
    if path is None:
        return normalize_config({})
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8-sig")
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {p}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read config file {p}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"config is not valid JSON: {exc.msg} (line {exc.lineno})") from exc
    return normalize_config(data, base_dir=p.expanduser().resolve().parent)


def parse_env_text(text: str) -> dict[str, str]:
    """Parse simple KEY=VALUE lines; never echo values in errors."""
    values: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise ConfigError(f"env file line {lineno}: expected KEY=VALUE")
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not ENV_NAME_RE.match(key):
            raise ConfigError(f"env file line {lineno}: invalid variable name")
        value_text = raw_value.strip()
        if value_text.startswith("'"):
            if len(value_text) < 2 or not value_text.endswith("'"):
                raise ConfigError(f"env file line {lineno}: unterminated single-quoted value")
            value = value_text[1:-1]
        elif value_text.startswith('"'):
            if len(value_text) < 2 or not value_text.endswith('"'):
                raise ConfigError(f"env file line {lineno}: unterminated double-quoted value")
            try:
                value = json.loads(value_text)
            except json.JSONDecodeError as exc:
                raise ConfigError(f"env file line {lineno}: invalid double-quoted value") from exc
            if not isinstance(value, str):
                raise ConfigError(f"env file line {lineno}: double-quoted value must be a string")
        else:
            # Strip an unquoted trailing comment introduced by whitespace + '#'.
            value = re.split(r"\s+#", value_text, maxsplit=1)[0].strip()
        values[key] = value
    return values


def load_env_file(path: str | Path) -> dict[str, str]:
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8-sig")
    except FileNotFoundError as exc:
        raise ConfigError(f"env file not found: {p}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read env file {p}: {exc}") from exc
    return parse_env_text(text)


def build_environ(env_file: str | Path | None = None, *, base: dict | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    if env_file is not None:
        file_values = load_env_file(env_file)
        # Process environment wins over values from the local file.
        for key, value in file_values.items():
            env.setdefault(key, value)
    return env
