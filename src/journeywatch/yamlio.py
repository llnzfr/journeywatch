"""Small dependency-free YAML reader/writer for journey check documents.

Supported: block mappings and sequences, nested structures, quoted and plain
scalars, flow collections ({...} and [...]), literal/folded block scalars and
comments. Anchors, aliases, tags and multi-document streams are not supported;
an explicit error is raised for anchors and aliases instead of guessing.
"""

from __future__ import annotations

import json
import re

_INT_RE = re.compile(r"^[-+]?(?:0|[1-9][0-9_]*)$")
_FLOAT_RE = re.compile(r"^[-+]?(?:[0-9][0-9_]*\.[0-9_]*|\.[0-9]+|[0-9][0-9_]*[eE][-+]?[0-9]+)(?:[eE][-+]?[0-9]+)?$")
_SPECIAL_PLAIN = set("-?:,[]{}#&*!|>'\"%@`")
_RESERVED = {"true", "false", "null", "~", "yes", "no", "on", "off"}


class YamlError(ValueError):
    pass


def _strip_comment(line: str) -> str:
    out: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote == '"':
            out.append(ch)
            if ch == "\\" and i + 1 < len(line):
                out.append(line[i + 1])
                i += 2
                continue
            if ch == '"':
                quote = None
        elif quote == "'":
            out.append(ch)
            if ch == "'":
                if i + 1 < len(line) and line[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                quote = None
        else:
            if ch in ('"', "'"):
                quote = ch
                out.append(ch)
            elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
                break
            else:
                out.append(ch)
        i += 1
    return "".join(out)


def _plain_scalar(text: str):
    s = text.strip()
    if s == "":
        return None
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return s[1:-1]
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    low = s.lower()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if _INT_RE.match(s):
        try:
            return int(s.replace("_", ""))
        except ValueError:
            pass
    if _FLOAT_RE.match(s):
        try:
            return float(s.replace("_", ""))
        except ValueError:
            pass
    return s


class _FlowParser:
    def __init__(self, text: str):
        self.text = text
        self.pos = 0

    def error(self, msg: str):
        raise YamlError(f"flow collection at column {self.pos + 1}: {msg}")

    def skip_ws(self):
        while self.pos < len(self.text) and self.text[self.pos] in " \t\r\n":
            self.pos += 1

    def parse(self):
        self.skip_ws()
        value = self.value()
        self.skip_ws()
        if self.pos != len(self.text):
            self.error("unexpected trailing characters")
        return value

    def value(self):
        self.skip_ws()
        if self.pos >= len(self.text):
            self.error("unexpected end")
        ch = self.text[self.pos]
        if ch == "[":
            return self.sequence()
        if ch == "{":
            return self.mapping()
        if ch == '"':
            return self.quoted('"')
        if ch == "'":
            return self.quoted("'")
        return self.bare(stop_on_colon=False)

    def quoted(self, quote: str):
        start = self.pos
        self.pos += 1
        if quote == '"':
            escaped = False
            while self.pos < len(self.text):
                ch = self.text[self.pos]
                self.pos += 1
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    raw = self.text[start:self.pos]
                    try:
                        return json.loads(raw)
                    except json.JSONDecodeError:
                        return raw[1:-1]
            self.error("unterminated double-quoted string")
        buf: list[str] = []
        while self.pos < len(self.text):
            ch = self.text[self.pos]
            if ch == "'":
                if self.pos + 1 < len(self.text) and self.text[self.pos + 1] == "'":
                    buf.append("'")
                    self.pos += 2
                    continue
                self.pos += 1
                return "".join(buf)
            buf.append(ch)
            self.pos += 1
        self.error("unterminated single-quoted string")

    def bare(self, stop_on_colon: bool):
        start = self.pos
        while self.pos < len(self.text):
            ch = self.text[self.pos]
            if ch in ",]}":
                break
            if stop_on_colon and ch == ":":
                break
            self.pos += 1
        token = self.text[start:self.pos].strip()
        if not token:
            self.error("empty scalar")
        return _plain_scalar(token)

    def sequence(self):
        self.pos += 1
        out: list = []
        self.skip_ws()
        if self.pos < len(self.text) and self.text[self.pos] == "]":
            self.pos += 1
            return out
        while True:
            out.append(self.value())
            self.skip_ws()
            if self.pos >= len(self.text):
                self.error("unterminated sequence")
            ch = self.text[self.pos]
            if ch == ",":
                self.pos += 1
                self.skip_ws()
                if self.pos < len(self.text) and self.text[self.pos] == "]":
                    self.pos += 1
                    return out
                continue
            if ch == "]":
                self.pos += 1
                return out
            self.error("expected ',' or ']'")

    def mapping(self):
        self.pos += 1
        out: dict = {}
        self.skip_ws()
        if self.pos < len(self.text) and self.text[self.pos] == "}":
            self.pos += 1
            return out
        while True:
            self.skip_ws()
            if self.pos >= len(self.text):
                self.error("unterminated mapping")
            ch = self.text[self.pos]
            if ch == '"':
                key = self.quoted('"')
            elif ch == "'":
                key = self.quoted("'")
            else:
                key = self.bare(stop_on_colon=True)
            self.skip_ws()
            if self.pos >= len(self.text) or self.text[self.pos] != ":":
                self.error("expected ':' after mapping key")
            self.pos += 1
            out[str(key)] = self.value()
            self.skip_ws()
            if self.pos >= len(self.text):
                self.error("unterminated mapping")
            ch = self.text[self.pos]
            if ch == ",":
                self.pos += 1
                self.skip_ws()
                if self.pos < len(self.text) and self.text[self.pos] == "}":
                    self.pos += 1
                    return out
                continue
            if ch == "}":
                self.pos += 1
                return out
            self.error("expected ',' or '}'")


def parse_scalar(text: str):
    s = _strip_comment(text).strip()
    if not s:
        return None
    if s[0] in "[{":
        return _FlowParser(s).parse()
    return _plain_scalar(s)


def _split_mapping(content: str) -> tuple[str, str] | None:
    quote: str | None = None
    i = 0
    while i < len(content):
        ch = content[i]
        if quote == '"':
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                quote = None
        elif quote == "'":
            if ch == "'":
                if i + 1 < len(content) and content[i + 1] == "'":
                    i += 2
                    continue
                quote = None
        else:
            if ch in ('"', "'"):
                quote = ch
            elif ch == ":" and (i + 1 == len(content) or content[i + 1] in " \t"):
                return content[:i], content[i + 1:]
        i += 1
    return None


class _Parser:
    def __init__(self, text: str):
        self.lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        self.i = 0

    def _indent_of(self, raw: str) -> int:
        return len(raw) - len(raw.lstrip(" "))

    def _skip(self):
        while self.i < len(self.lines):
            raw = self.lines[self.i]
            if "\t" in raw[: len(raw) - len(raw.lstrip(" \t"))]:
                raise YamlError(f"line {self.i + 1}: tabs are not allowed for indentation")
            stripped = raw.strip()
            if stripped == "" or stripped.startswith("#") or stripped in ("---", "..."):
                self.i += 1
                continue
            break

    def _peek(self):
        self._skip()
        if self.i >= len(self.lines):
            return None
        raw = self.lines[self.i]
        content = _strip_comment(raw).strip()
        if not content:
            self.i += 1
            return self._peek()
        return raw, self._indent_of(raw), content

    def parse(self):
        self._skip()
        if self.i >= len(self.lines):
            return None
        peek = self._peek()
        assert peek is not None
        _, indent, _ = peek
        value = self._node(indent)
        self._skip()
        if self.i < len(self.lines):
            raise YamlError(f"line {self.i + 1}: unexpected content after document root")
        return value

    def _node(self, indent: int):
        peek = self._peek()
        if peek is None:
            return None
        raw, actual_indent, content = peek
        if actual_indent < indent:
            return None
        if actual_indent > indent:
            raise YamlError(f"line {self.i + 1}: unexpected indentation")
        if content == "-" or content.startswith("- "):
            return self._sequence(indent)
        return self._mapping(indent)

    def _block_scalar(self, parent_indent: int, indicator: str) -> str:
        style = indicator[0]
        chomp = indicator[1:2] if len(indicator) > 1 and indicator[1] in "+-" else ""
        collected: list[str] = []
        min_indent: int | None = None
        while self.i < len(self.lines):
            raw = self.lines[self.i]
            if raw.strip() == "":
                collected.append("")
                self.i += 1
                continue
            ind = self._indent_of(raw)
            if ind <= parent_indent:
                break
            if min_indent is None or ind < min_indent:
                min_indent = ind
            collected.append(raw)
            self.i += 1
        # Drop trailing blank lines unless keep (+) is requested.
        trailing = 0
        while collected and collected[-1] == "":
            collected.pop()
            trailing += 1
        if min_indent is None:
            min_indent = parent_indent + 1
        dedented: list[str] = []
        for raw in collected:
            if raw == "":
                dedented.append("")
            else:
                dedented.append(raw[min_indent:])
        if style == ">":
            parts: list[str] = []
            for idx, line in enumerate(dedented):
                if idx == 0:
                    parts.append(line)
                elif line == "":
                    parts.append("\n")
                elif dedented[idx - 1] == "":
                    parts.append(line)
                else:
                    parts.append(" " + line)
            text = "".join(parts)
        else:
            text = "\n".join(dedented)
        if chomp == "-":
            return text
        if chomp == "+":
            return text + "\n" * (1 + trailing)
        return text + ("\n" if text else "")

    def _key(self, raw_key: str) -> str:
        key = raw_key.strip()
        parsed = _plain_scalar(key)
        if isinstance(parsed, (dict, list)):
            raise YamlError(f"line {self.i + 1}: collection keys are not supported")
        return "" if parsed is None else str(parsed)

    def _mapping(self, indent: int, first: tuple[str, str] | None = None) -> dict:
        out: dict = {}
        pending = first
        while True:
            if pending is not None:
                raw_key, raw_value = pending
                pending = None
                line_no = self.i + 1
            else:
                peek = self._peek()
                if peek is None:
                    break
                raw, actual_indent, content = peek
                if actual_indent < indent:
                    break
                if actual_indent > indent:
                    raise YamlError(f"line {self.i + 1}: unexpected indentation in mapping")
                if content == "-" or content.startswith("- "):
                    break
                line_no = self.i + 1
                split = _split_mapping(content)
                if split is None:
                    raise YamlError(f"line {self.i + 1}: expected 'key: value'")
                raw_key, raw_value = split
                self.i += 1
            key = self._key(raw_key)
            if key in out:
                raise YamlError(f"line {line_no}: duplicate key {key!r}")
            value_text = _strip_comment(raw_value).strip()
            if value_text == "":
                peek = self._peek()
                if peek is not None and peek[1] > indent:
                    out[key] = self._node(peek[1])
                else:
                    out[key] = None
            elif value_text[0] in "|>" and re.match(r"^[|>][+-]?[0-9]?$", value_text):
                out[key] = self._block_scalar(indent, value_text)
            else:
                out[key] = parse_scalar(value_text)
        return out

    def _sequence(self, indent: int):
        out: list = []
        while True:
            peek = self._peek()
            if peek is None:
                break
            raw, actual_indent, content = peek
            if actual_indent < indent:
                break
            if actual_indent > indent:
                raise YamlError(f"line {self.i + 1}: unexpected indentation in sequence")
            if not (content == "-" or content.startswith("- ")):
                break
            rest = content[1:].strip()
            if rest == "":
                self.i += 1
                nxt = self._peek()
                if nxt is not None and nxt[1] > indent:
                    out.append(self._node(nxt[1]))
                else:
                    out.append(None)
                continue
            # Compute the column where the item content starts and rewrite the
            # current line without the dash so nested mappings line up naturally.
            dash_pos = raw.find("-", actual_indent)
            after_dash = raw[dash_pos + 1 :]
            leading = len(after_dash) - len(after_dash.lstrip(" "))
            item_indent = dash_pos + 1 + leading
            stripped_rest = _strip_comment(after_dash[leading:]).strip()
            if stripped_rest == "-" or stripped_rest.startswith("- "):
                self.lines[self.i] = " " * item_indent + after_dash[leading:]
                out.append(self._sequence(item_indent))
            elif _split_mapping(stripped_rest) is not None:
                self.lines[self.i] = " " * item_indent + after_dash[leading:]
                out.append(self._mapping(item_indent))
            else:
                self.i += 1
                out.append(parse_scalar(after_dash))
        return out


def _reject_anchors(text: str) -> None:
    for line in text.splitlines():
        code = _strip_comment(line)
        if re.search(r"(^|[\s:\-])(&[A-Za-z0-9_-]+|\*[A-Za-z0-9_-]+)\s*$", code):
            raise YamlError("YAML anchors and aliases are not supported")


def loads(text: str):
    stripped = text.lstrip("\ufeff \t\r\n")
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            pass
    _reject_anchors(text)
    return _Parser(text).parse()


def load(path: str):
    with open(path, "r", encoding="utf-8-sig") as fh:
        text = fh.read()
    return loads(text)


def _format_key(key) -> str:
    return _format_scalar(str(key))


def _needs_quotes(s: str) -> bool:
    if s == "" or s != s.strip() or "\n" in s or "\t" in s:
        return True
    if s.lower() in _RESERVED:
        return True
    if _INT_RE.match(s) or _FLOAT_RE.match(s):
        return True
    if s[0] in _SPECIAL_PLAIN:
        return True
    if ": " in s or " #" in s or s.endswith(":"):
        return True
    return False


def _format_scalar(value) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        return str(value)
    s = str(value)
    if _needs_quotes(s):
        return json.dumps(s, ensure_ascii=False)
    return s


def _emit(value, indent: int, lines: list[str]) -> None:
    pad = " " * indent
    if isinstance(value, dict):
        if not value:
            lines.append(pad + "{}")
            return
        for key, child in value.items():
            k = _format_key(key)
            if isinstance(child, dict) and child:
                lines.append(f"{pad}{k}:")
                _emit(child, indent + 2, lines)
            elif isinstance(child, list) and child:
                lines.append(f"{pad}{k}:")
                _emit(child, indent + 2, lines)
            elif isinstance(child, dict):
                lines.append(f"{pad}{k}: {{}}")
            elif isinstance(child, list):
                lines.append(f"{pad}{k}: []")
            else:
                lines.append(f"{pad}{k}: {_format_scalar(child)}")
    elif isinstance(value, list):
        if not value:
            lines.append(pad + "[]")
            return
        for item in value:
            if isinstance(item, dict) and item:
                lines.append(pad + "-")
                _emit(item, indent + 2, lines)
            elif isinstance(item, list) and item:
                lines.append(pad + "-")
                _emit(item, indent + 2, lines)
            elif isinstance(item, dict):
                lines.append(pad + "- {}")
            elif isinstance(item, list):
                lines.append(pad + "- []")
            else:
                lines.append(pad + "- " + _format_scalar(item))
    else:
        lines.append(pad + _format_scalar(value))


def dumps(value) -> str:
    lines: list[str] = []
    _emit(value, 0, lines)
    return "\n".join(lines) + "\n"
