"""Small JSONPath subset used by journey checks.

Supported: `$`, `.key`, `['key']`, `["key"]`, `[index]` (non-negative). No
wildcards, slices, filters or recursive descent. The full string must match.
"""

from __future__ import annotations

import re


class JsonPathError(ValueError):
    pass


_IDENT_RE = re.compile(r"[A-Za-z0-9_-]+")


def parse_path(path: str) -> list[tuple[str, object]]:
    if not isinstance(path, str) or len(path) > 256:
        raise JsonPathError("JSON path must be a string of at most 256 characters")
    if not path.startswith("$"):
        raise JsonPathError("JSON path must start with '$'")
    tokens: list[tuple[str, object]] = []
    i = 1
    n = len(path)
    while i < n:
        ch = path[i]
        if ch == ".":
            i += 1
            m = _IDENT_RE.match(path, i)
            if not m:
                raise JsonPathError(f"invalid property at position {i}")
            tokens.append(("key", m.group(0)))
            i = m.end()
        elif ch == "[":
            i += 1
            if i >= n:
                raise JsonPathError("unterminated '['")
            if path[i] in ("'", '"'):
                quote = path[i]
                i += 1
                buf: list[str] = []
                closed = False
                while i < n:
                    c = path[i]
                    if c == "\\" and i + 1 < n:
                        buf.append(path[i + 1])
                        i += 2
                        continue
                    if c == quote:
                        closed = True
                        i += 1
                        break
                    buf.append(c)
                    i += 1
                if not closed:
                    raise JsonPathError("unterminated quoted key")
                if i >= n or path[i] != "]":
                    raise JsonPathError("expected ']' after quoted key")
                i += 1
                tokens.append(("key", "".join(buf)))
            else:
                m = re.match(r"[0-9]+", path[i:])
                if not m:
                    raise JsonPathError("bracket index must be a non-negative integer or quoted key")
                tokens.append(("index", int(m.group(0))))
                i += len(m.group(0))
                if i >= n or path[i] != "]":
                    raise JsonPathError("expected ']' after index")
                i += 1
        else:
            raise JsonPathError(f"unexpected character {ch!r} at position {i}")
    return tokens


def get_path(document, path: str) -> tuple[bool, object]:
    tokens = parse_path(path)
    current = document
    for kind, value in tokens:
        if kind == "key":
            if not isinstance(current, dict) or value not in current:
                return False, None
            current = current[value]
        else:
            if not isinstance(current, list) or not isinstance(value, int) or value >= len(current):
                return False, None
            current = current[value]
    return True, current


def json_type_name(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "unknown"


def matches_type(value, expected: str) -> bool:
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return json_type_name(value) == expected
