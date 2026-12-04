"""Zero-dependency deterministic YAML subset serializer and parser for package manifests."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

_INT_RE = re.compile(r"^[+-]?(?:0|[1-9][0-9]*)$")
_FLOAT_RE = re.compile(
    r"^[+-]?(?:(?:0|[1-9][0-9]*)\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$"
    r"|^[+-]?(?:0|[1-9][0-9]*)[eE][+-]?[0-9]+$"
)
_LEADING_ZERO_NUM_RE = re.compile(r"^[+-]?0[0-9]+$")
_RESERVED_WORDS = frozenset(
    {
        "null",
        "nil",
        "none",
        "~",
        "true",
        "false",
        "yes",
        "no",
        "on",
        "off",
        "y",
        "n",
        ".nan",
        ".inf",
        "-.inf",
        "+.inf",
    }
)
_INDICATOR_START = frozenset("-?:,[]{}#&*!|>'\"%@`")
_FORBIDDEN_PLAIN_CHARS = frozenset("\"'\\[]{}")


class YamlError(ValueError):
    """Raised when YAML serialization or parsing fails."""


@dataclass(frozen=True)
class _Line:
    lineno: int
    indent: int
    text: str  # comment-stripped, right-stripped, leading indent removed


def _needs_quoting(value: str) -> bool:
    if not value:
        return True
    if value != value.strip():
        return True
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return True
    lower = value.lower()
    if lower in _RESERVED_WORDS:
        return True
    if _INT_RE.fullmatch(value) or _FLOAT_RE.fullmatch(value):
        return True
    if _LEADING_ZERO_NUM_RE.fullmatch(value):
        return True
    if value[0] in _INDICATOR_START:
        return True
    if any(ch in _FORBIDDEN_PLAIN_CHARS for ch in value):
        return True
    if ": " in value or ":\t" in value or value.endswith(":"):
        return True
    return " #" in value or "\t#" in value


def _quote_string(value: str) -> str:
    out: list[str] = ['"']
    for ch in value:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 32 or ord(ch) == 127:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _format_key(key: Any) -> str:
    if not isinstance(key, str):
        raise YamlError(f"YAML mapping keys must be strings, got {type(key).__name__}")
    if not key or _needs_quoting(key) or ":" in key:
        return _quote_string(key)
    return key


def _format_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return ".nan"
        if math.isinf(value):
            return ".inf" if value > 0 else "-.inf"
        return repr(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, str):
        return _quote_string(value) if _needs_quoting(value) else value
    raise YamlError(f"Unsupported YAML scalar type: {type(value).__name__}")


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, bool | int | float | str | date | datetime)


def _dump_node(value: Any, indent: int, lines: list[str]) -> None:
    prefix = " " * indent
    if isinstance(value, dict):
        if not value:
            lines.append(f"{prefix}{{}}")
            return
        for k, v in value.items():
            key_str = _format_key(k)
            if _is_scalar(v):
                lines.append(f"{prefix}{key_str}: {_format_scalar(v)}")
            elif isinstance(v, dict) and not v:
                lines.append(f"{prefix}{key_str}: {{}}")
            elif isinstance(v, list | tuple) and not v:
                lines.append(f"{prefix}{key_str}: []")
            else:
                lines.append(f"{prefix}{key_str}:")
                _dump_node(v, indent + 2, lines)
        return

    if isinstance(value, list | tuple):
        if not value:
            lines.append(f"{prefix}[]")
            return
        for item in value:
            if _is_scalar(item):
                lines.append(f"{prefix}- {_format_scalar(item)}")
            elif isinstance(item, dict):
                if not item:
                    lines.append(f"{prefix}- {{}}")
                else:
                    items = list(item.items())
                    first_k, first_v = items[0]
                    first_key_str = _format_key(first_k)
                    if _is_scalar(first_v):
                        lines.append(f"{prefix}- {first_key_str}: {_format_scalar(first_v)}")
                    elif isinstance(first_v, dict) and not first_v:
                        lines.append(f"{prefix}- {first_key_str}: {{}}")
                    elif isinstance(first_v, list | tuple) and not first_v:
                        lines.append(f"{prefix}- {first_key_str}: []")
                    else:
                        lines.append(f"{prefix}- {first_key_str}:")
                        _dump_node(first_v, indent + 4, lines)
                    if len(items) > 1:
                        _dump_node(dict(items[1:]), indent + 2, lines)
            elif isinstance(item, list | tuple):
                if not item:
                    lines.append(f"{prefix}- []")
                else:
                    lines.append(f"{prefix}-")
                    _dump_node(item, indent + 2, lines)
            else:
                raise YamlError(f"Unsupported YAML sequence item type: {type(item).__name__}")
        return

    raise YamlError(f"Unsupported YAML value type: {type(value).__name__}")


def dump_yaml(data: Any) -> str:
    """Serialize a Python value (dict, list, scalar) to deterministic YAML."""
    if _is_scalar(data):
        return _format_scalar(data) + "\n"
    lines: list[str] = []
    _dump_node(data, 0, lines)
    return "\n".join(lines) + "\n"


def _strip_comment(raw: str) -> str:
    in_single = False
    in_double = False
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if in_double:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                if i + 1 < n and raw[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#" and (i == 0 or raw[i - 1] in (" ", "\t")):
                return raw[:i].rstrip()
        i += 1
    return raw.rstrip()


def _parse_double_quoted(text: str, start: int = 0) -> tuple[str, int]:
    if start >= len(text) or text[start] != '"':
        raise YamlError("Expected opening double quote")
    i = start + 1
    n = len(text)
    out: list[str] = []
    while i < n:
        ch = text[i]
        if ch == '"':
            return "".join(out), i + 1
        if ch == "\\":
            i += 1
            if i >= n:
                raise YamlError("Unterminated escape sequence in double-quoted string")
            esc = text[i]
            if esc == "n":
                out.append("\n")
            elif esc == "r":
                out.append("\r")
            elif esc == "t":
                out.append("\t")
            elif esc == "b":
                out.append("\b")
            elif esc == "f":
                out.append("\f")
            elif esc == "0":
                out.append("\0")
            elif esc in ('"', "\\", "/"):
                out.append(esc)
            elif esc == "x":
                hex_part = text[i + 1 : i + 3]
                if len(hex_part) != 2:
                    raise YamlError("Invalid \\x escape in double-quoted string")
                out.append(chr(int(hex_part, 16)))
                i += 2
            elif esc == "u":
                hex_part = text[i + 1 : i + 5]
                if len(hex_part) != 4:
                    raise YamlError("Invalid \\u escape in double-quoted string")
                out.append(chr(int(hex_part, 16)))
                i += 4
            elif esc == "U":
                hex_part = text[i + 1 : i + 9]
                if len(hex_part) != 8:
                    raise YamlError("Invalid \\U escape in double-quoted string")
                out.append(chr(int(hex_part, 16)))
                i += 8
            else:
                raise YamlError(f"Unsupported escape \\{esc} in double-quoted string")
            i += 1
            continue
        out.append(ch)
        i += 1
    raise YamlError("Unterminated double-quoted string")


def _parse_single_quoted(text: str, start: int = 0) -> tuple[str, int]:
    if start >= len(text) or text[start] != "'":
        raise YamlError("Expected opening single quote")
    i = start + 1
    n = len(text)
    out: list[str] = []
    while i < n:
        ch = text[i]
        if ch == "'":
            if i + 1 < n and text[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    raise YamlError("Unterminated single-quoted string")


def _parse_plain_scalar(token: str) -> Any:
    if token == "":
        return None
    lower = token.lower()
    if lower in ("null", "~"):
        return None
    if lower == "true":
        return True
    if lower == "false":
        return False
    if lower == ".nan":
        return float("nan")
    if lower in (".inf", "+.inf"):
        return float("inf")
    if lower == "-.inf":
        return float("-inf")
    if _INT_RE.fullmatch(token):
        return int(token)
    if _FLOAT_RE.fullmatch(token):
        return float(token)
    return token


def _skip_ws(text: str, idx: int) -> int:
    while idx < len(text) and text[idx] in (" ", "\t", "\n", "\r"):
        idx += 1
    return idx


def _parse_flow_value(text: str, idx: int) -> tuple[Any, int]:
    idx = _skip_ws(text, idx)
    if idx >= len(text):
        raise YamlError("Unexpected end of flow YAML value")
    ch = text[idx]
    if ch == "[":
        idx += 1
        items: list[Any] = []
        idx = _skip_ws(text, idx)
        if idx < len(text) and text[idx] == "]":
            return items, idx + 1
        while True:
            val, idx = _parse_flow_value(text, idx)
            items.append(val)
            idx = _skip_ws(text, idx)
            if idx >= len(text):
                raise YamlError("Unterminated flow sequence '['")
            if text[idx] == "]":
                return items, idx + 1
            if text[idx] != ",":
                raise YamlError(f"Expected ',' or ']' in flow sequence at position {idx}")
            idx += 1
            idx = _skip_ws(text, idx)
            if idx < len(text) and text[idx] == "]":
                return items, idx + 1

    if ch == "{":
        idx += 1
        mapping: dict[str, Any] = {}
        idx = _skip_ws(text, idx)
        if idx < len(text) and text[idx] == "}":
            return mapping, idx + 1
        while True:
            idx = _skip_ws(text, idx)
            if idx >= len(text):
                raise YamlError("Unterminated flow mapping '{'")
            if text[idx] == '"':
                key, idx = _parse_double_quoted(text, idx)
            elif text[idx] == "'":
                key, idx = _parse_single_quoted(text, idx)
            else:
                start = idx
                while idx < len(text) and text[idx] not in (":", ",", "}", "{", "[", "]"):
                    idx += 1
                key = text[start:idx].strip()
                if not key:
                    raise YamlError("Empty key in flow mapping")
            idx = _skip_ws(text, idx)
            if idx >= len(text) or text[idx] != ":":
                raise YamlError(f"Expected ':' after flow mapping key {key!r}")
            idx += 1
            val, idx = _parse_flow_value(text, idx)
            if key in mapping:
                raise YamlError(f"Duplicate key {key!r} in flow mapping")
            mapping[key] = val
            idx = _skip_ws(text, idx)
            if idx >= len(text):
                raise YamlError("Unterminated flow mapping '{'")
            if text[idx] == "}":
                return mapping, idx + 1
            if text[idx] != ",":
                raise YamlError(f"Expected ',' or '}}' in flow mapping at position {idx}")
            idx += 1
            idx = _skip_ws(text, idx)
            if idx < len(text) and text[idx] == "}":
                return mapping, idx + 1

    if ch == '"':
        return _parse_double_quoted(text, idx)
    if ch == "'":
        return _parse_single_quoted(text, idx)

    start = idx
    while idx < len(text) and text[idx] not in (",", "]", "}"):
        idx += 1
    token = text[start:idx].strip()
    return _parse_plain_scalar(token), idx


def _parse_inline_value(text: str, lineno: int) -> Any:
    stripped = text.strip()
    if not stripped:
        return None
    if stripped[0] in ("[", "{"):
        val, end = _parse_flow_value(stripped, 0)
        if _skip_ws(stripped, end) != len(stripped):
            raise YamlError(f"Line {lineno}: trailing characters after flow value")
        return val
    if stripped[0] == '"':
        val, end = _parse_double_quoted(stripped, 0)
        if stripped[end:].strip():
            raise YamlError(f"Line {lineno}: trailing characters after double-quoted string")
        return val
    if stripped[0] == "'":
        val, end = _parse_single_quoted(stripped, 0)
        if stripped[end:].strip():
            raise YamlError(f"Line {lineno}: trailing characters after single-quoted string")
        return val
    return _parse_plain_scalar(stripped)


def _split_mapping_entry(text: str, lineno: int) -> tuple[str, str] | None:
    """Split `key: rest` if `text` is a mapping entry; otherwise return None."""
    if not text:
        return None
    if text[0] in ("-", "[", "{"):
        return None
    if text[0] == '"':
        key, end = _parse_double_quoted(text, 0)
        rest = text[end:]
        if not rest.startswith(":"):
            return None
        after = rest[1:]
        if after and after[0] not in (" ", "\t"):
            return None
        return key, after.strip()
    if text[0] == "'":
        key, end = _parse_single_quoted(text, 0)
        rest = text[end:]
        if not rest.startswith(":"):
            return None
        after = rest[1:]
        if after and after[0] not in (" ", "\t"):
            return None
        return key, after.strip()

    for i, ch in enumerate(text):
        if ch == ":" and (i + 1 == len(text) or text[i + 1] in (" ", "\t")):
            key = text[:i].strip()
            if not key:
                raise YamlError(f"Line {lineno}: empty mapping key")
            return key, text[i + 1 :].strip()
    return None


class _Parser:
    def __init__(self, raw_lines: list[str]) -> None:
        self.raw_lines = raw_lines
        self.tokens: list[_Line] = []
        for idx, raw in enumerate(raw_lines, start=1):
            if "\t" in raw[: len(raw) - len(raw.lstrip(" \t"))]:
                raise YamlError(f"Line {idx}: tabs are not allowed in YAML indentation")
            stripped = _strip_comment(raw)
            if not stripped.strip():
                continue
            indent = len(stripped) - len(stripped.lstrip(" "))
            content = stripped[indent:]
            if indent == 0 and content in ("---", "..."):
                continue
            self.tokens.append(_Line(lineno=idx, indent=indent, text=content))
        self.pos = 0

    def parse(self) -> Any:
        if not self.tokens:
            return None
        val = self._parse_block(self.tokens[0].indent)
        if self.pos < len(self.tokens):
            tok = self.tokens[self.pos]
            raise YamlError(
                f"Line {tok.lineno}: unexpected trailing content at indent {tok.indent}"
            )
        return val

    def _peek(self) -> _Line | None:
        if self.pos < len(self.tokens):
            return self.tokens[self.pos]
        return None

    def _is_seq_line(self, tok: _Line) -> bool:
        return tok.text == "-" or tok.text.startswith("- ")

    def _parse_block_scalar(self, header: str, parent_indent: int, header_lineno: int) -> str:
        style = header[0]  # '|' or '>'
        rest = header[1:]
        chomp = "clip"
        explicit_indent: int | None = None
        for ch in rest:
            if ch == "-":
                chomp = "strip"
            elif ch == "+":
                chomp = "keep"
            elif ch.isdigit() and ch != "0":
                explicit_indent = int(ch)
            else:
                raise YamlError(f"Line {header_lineno}: invalid block scalar header {header!r}")

        # Scan raw lines after header_lineno so blank lines and '#' inside block stay intact.
        raw_idx = header_lineno  # 1-based header_lineno -> next line is index header_lineno
        collected: list[tuple[int, str]] = []
        block_indent: int | None = (
            parent_indent + explicit_indent if explicit_indent is not None else None
        )

        while raw_idx < len(self.raw_lines):
            raw = self.raw_lines[raw_idx].rstrip("\r\n")
            if not raw.strip():
                collected.append((0, ""))
                raw_idx += 1
                continue
            leading = len(raw) - len(raw.lstrip(" "))
            if block_indent is None:
                if leading <= parent_indent:
                    break
                block_indent = leading
            if leading < block_indent:
                break
            collected.append((leading, raw[block_indent:]))
            raw_idx += 1

        # Advance self.pos past any tokenized lines consumed by this block scalar.
        while self.pos < len(self.tokens) and self.tokens[self.pos].lineno <= raw_idx:
            self.pos += 1

        # Trim trailing empty lines according to chomping indicator.
        trailing_empty = 0
        while collected and collected[-1][1] == "":
            collected.pop()
            trailing_empty += 1

        content_lines = [line for _, line in collected]
        if style == "|":
            body = "\n".join(content_lines)
        else:
            # Folded scalar: join non-empty unindented consecutive lines with spaces.
            folded_parts: list[str] = []
            for idx_line, line in enumerate(content_lines):
                if idx_line == 0:
                    folded_parts.append(line)
                elif (
                    line == ""
                    or content_lines[idx_line - 1] == ""
                    or line.startswith(" ")
                    or content_lines[idx_line - 1].startswith(" ")
                ):
                    folded_parts.append("\n" + line)
                else:
                    folded_parts.append(" " + line)
            body = "".join(folded_parts)

        if not content_lines and chomp != "keep":
            return ""
        if chomp == "strip":
            return body
        if chomp == "keep":
            return body + "\n" * (1 + trailing_empty)
        return body + "\n"

    def _parse_block(self, expected_indent: int) -> Any:
        tok = self._peek()
        if tok is None or tok.indent < expected_indent:
            return None
        if tok.indent > expected_indent:
            raise YamlError(
                f"Line {tok.lineno}: unexpected indentation {tok.indent} "
                f"(expected {expected_indent})"
            )
        if self._is_seq_line(tok):
            return self._parse_sequence(expected_indent)
        if _split_mapping_entry(tok.text, tok.lineno) is not None:
            return self._parse_mapping(expected_indent)
        self.pos += 1
        return _parse_inline_value(tok.text, tok.lineno)

    def _parse_mapping(self, indent: int) -> dict[str, Any]:
        result: dict[str, Any] = {}
        while True:
            tok = self._peek()
            if tok is None or tok.indent < indent:
                break
            if tok.indent > indent:
                raise YamlError(f"Line {tok.lineno}: unexpected indentation inside mapping")
            if self._is_seq_line(tok):
                break
            split = _split_mapping_entry(tok.text, tok.lineno)
            if split is None:
                raise YamlError(f"Line {tok.lineno}: expected 'key: value' entry, got {tok.text!r}")
            key, rest = split
            if key in result:
                raise YamlError(f"Line {tok.lineno}: duplicate mapping key {key!r}")
            self.pos += 1
            if rest in ("|", "|-", "|+", ">", ">-", ">+") or (
                len(rest) >= 2 and rest[0] in ("|", ">") and rest[1:].lstrip("-+").isdigit()
            ):
                result[key] = self._parse_block_scalar(rest, indent, tok.lineno)
            elif rest != "":
                result[key] = _parse_inline_value(rest, tok.lineno)
            else:
                nxt = self._peek()
                if nxt is not None and nxt.indent > indent:
                    result[key] = self._parse_block(nxt.indent)
                elif nxt is not None and nxt.indent == indent and self._is_seq_line(nxt):
                    result[key] = self._parse_sequence(indent)
                else:
                    result[key] = None
        return result

    def _parse_sequence(self, indent: int) -> list[Any]:
        items: list[Any] = []
        while True:
            tok = self._peek()
            if tok is None or tok.indent < indent:
                break
            if tok.indent > indent:
                raise YamlError(f"Line {tok.lineno}: unexpected indentation inside sequence")
            if not self._is_seq_line(tok):
                break

            self.pos += 1
            rest = tok.text[1:].lstrip(" ")
            item_col = tok.indent + (len(tok.text) - len(tok.text[1:].lstrip(" ")))

            if not rest:
                nxt = self._peek()
                if nxt is not None and nxt.indent > indent:
                    items.append(self._parse_block(nxt.indent))
                else:
                    items.append(None)
                continue

            # Support nested inline sequence item `- - val`
            if rest == "-" or rest.startswith("- "):
                # Inject synthetic line at item_col for the nested sequence item.
                self.tokens.insert(self.pos, _Line(lineno=tok.lineno, indent=item_col, text=rest))
                items.append(self._parse_sequence(item_col))
                continue

            split = _split_mapping_entry(rest, tok.lineno)
            if split is not None:
                # Dict inside sequence: inject first key at `item_col` for uniform mapping parse.
                self.tokens.insert(self.pos, _Line(lineno=tok.lineno, indent=item_col, text=rest))
                items.append(self._parse_mapping(item_col))
                continue

            if rest in ("|", "|-", "|+", ">", ">-", ">+"):
                items.append(self._parse_block_scalar(rest, indent, tok.lineno))
            else:
                items.append(_parse_inline_value(rest, tok.lineno))
        return items


def load_yaml(text: str) -> Any:
    """Parse a YAML subset string into Python objects without external dependencies."""
    if not isinstance(text, str):
        raise YamlError("YAML input must be a string")
    parser = _Parser(text.splitlines())
    return parser.parse()
