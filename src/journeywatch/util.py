"""Small shared helpers."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone


def utc_now_iso(now: datetime | float | str | None = None) -> str:
    if now is None:
        dt = datetime.now(timezone.utc)
    elif isinstance(now, str):
        if not now.strip():
            raise TypeError("now string must not be empty")
        return now
    elif isinstance(now, (int, float)):
        dt = datetime.fromtimestamp(float(now), tz=timezone.utc)
    elif isinstance(now, datetime):
        dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
    else:
        raise TypeError("now must be a datetime, epoch seconds, an ISO timestamp string or None")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest_json(value) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()
