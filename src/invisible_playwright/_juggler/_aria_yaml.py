"""Pure-Python Aria snapshot YAML parser, key parser, and YAML renderer.

Self-contained port of Playwright 1.66.1's `packages/isomorphic/ariaSnapshot.ts`,
`packages/isomorphic/yaml.ts`, and `packages/isomorphic/ariaSnapshotRenderer.ts`
without requiring external YAML libraries at runtime.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple, Union


class AriaSnapshotError(ValueError):
    """Raised when an Aria snapshot YAML template cannot be parsed."""


class _KeyParseError(Exception):
    def __init__(self, message: str, pos: int) -> None:
        super().__init__(message)
        self.message = message
        self.pos = pos


# ── whitespace and text helpers ─────────────────────────────────────────────

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u00ad]")
_WS_RUN_RE = re.compile(r"[\r\n\s\t]+")


def normalize_whitespace(text: str) -> str:
    return _WS_RUN_RE.sub(" ", _ZERO_WIDTH_RE.sub("", text)).strip()


def text_value(value: str) -> Dict[str, str]:
    return {"raw": value, "normalized": normalize_whitespace(value)}


# ── AST nodes for the lightweight YAML subset ───────────────────────────────

@dataclass
class _Scalar:
    value: Any
    quoted: bool = False
    line: int = 1
    col: int = 1


@dataclass
class _Seq:
    items: List[Any]
    line: int = 1
    col: int = 1


@dataclass
class _Map:
    items: List[Tuple[_Scalar, Any]]
    line: int = 1
    col: int = 1


_YAMLNode = Union[_Scalar, _Seq, _Map]


# ── YAML scalar helpers ─────────────────────────────────────────────────────

_INT_RE = re.compile(r"^[+-]?(?:0|[1-9][0-9]*)$")
_HEX_RE = re.compile(r"^0x[0-9a-fA-F]+$")
_OCT_RE = re.compile(r"^0o[0-7]+$")
_FLOAT_RE = re.compile(
    r"^[+-]?(?:(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?|\d+[eE][+-]?\d+)$"
)
_BLOCK_HEADER_RE = re.compile(r"^([|>])([+-]?)([1-9])?(?:[ \t]*(?:#.*)?)?$")
_BLOCK_HEADER_ALT_RE = re.compile(r"^([|>])([1-9])?([+-]?)(?:[ \t]*(?:#.*)?)?$")


def _parse_plain_scalar(text: str) -> Any:
    if text in ("", "null", "Null", "NULL", "~"):
        return None
    if text in ("true", "True", "TRUE"):
        return True
    if text in ("false", "False", "FALSE"):
        return False
    if _INT_RE.match(text):
        return int(text)
    if _HEX_RE.match(text):
        return int(text, 16)
    if _OCT_RE.match(text):
        return int(text, 8)
    if _FLOAT_RE.match(text):
        return float(text)
    return text


def _strip_comment(s: str) -> str:
    """Strip an unquoted `# ...` comment preceded by whitespace (or at index 0)."""
    in_sq = False
    in_dq = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if in_dq:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_dq = False
        elif in_sq:
            if ch == "'":
                if i + 1 < n and s[i + 1] == "'":
                    i += 2
                    continue
                in_sq = False
        else:
            if ch == '"':
                in_dq = True
            elif ch == "'":
                in_sq = True
            elif ch == "#" and (i == 0 or s[i - 1] in (" ", "\t")):
                return s[:i].rstrip(" \t")
        i += 1
    return s.rstrip(" \t")


def _decode_double_quoted(raw: str, line_no: int, col: int, raw_line: str) -> Tuple[str, int]:
    """Parse a double-quoted YAML scalar starting at index 0 (`"`).
    Returns `(decoded, end_index_exclusive)`."""
    assert raw.startswith('"')
    out: List[str] = []
    i = 1
    n = len(raw)
    escapes = {
        "0": chr(0x00),  # YAML \0 NUL
        "a": chr(0x07),  # YAML \a BEL
        "b": chr(0x08),  # YAML \b BS
        "t": "\t",
        "\t": "\t",
        "n": "\n",
        "v": chr(0x0B),  # YAML \v VT
        "f": chr(0x0C),  # YAML \f FF
        "r": "\r",
        "e": chr(0x1B),  # YAML \e ESC
        " ": " ",
        '"': '"',
        "/": "/",
        "\\": "\\",
        "N": "\u0085",
        "_": "\u00a0",
        "L": "\u2028",
        "P": "\u2029",
    }
    while i < n:
        ch = raw[i]
        if ch == '"':
            return "".join(out), i + 1
        if ch == "\\":
            if i + 1 >= n:
                break
            nxt = raw[i + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
            elif nxt == "x" and i + 3 < n:
                out.append(chr(int(raw[i + 2 : i + 4], 16)))
                i += 4
            elif nxt == "u" and i + 5 < n:
                out.append(chr(int(raw[i + 2 : i + 6], 16)))
                i += 6
            elif nxt == "U" and i + 9 < n:
                out.append(chr(int(raw[i + 2 : i + 10], 16)))
                i += 10
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(ch)
            i += 1
    raise AriaSnapshotError(
        f"Missing closing quote at line {line_no}, column {col}:\n\n"
        f"{raw_line}\n{' ' * (col - 1)}^\n"
    )


def _decode_single_quoted(raw: str, line_no: int, col: int, raw_line: str) -> Tuple[str, int]:
    """Parse a single-quoted YAML scalar starting at index 0 (`'`).
    Returns `(decoded, end_index_exclusive)`."""
    assert raw.startswith("'")
    out: List[str] = []
    i = 1
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "'":
            if i + 1 < n and raw[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    raise AriaSnapshotError(
        f"Missing closing quote at line {line_no}, column {col}:\n\n"
        f"{raw_line}\n{' ' * (col - 1)}^\n"
    )


def _find_plain_colon(text: str) -> int:
    """Return the index of the first YAML mapping indicator `:` (followed by
    space, tab, or EOL) in a plain string, or -1 if none."""
    n = len(text)
    for i, ch in enumerate(text):
        if ch == ":" and (i + 1 == n or text[i + 1] in (" ", "\t")):
            return i
    return -1


# ── Pure-Python YAML parser ─────────────────────────────────────────────────

class _YamlParser:
    def __init__(self, text: str) -> None:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        self.raw_lines = normalized.split("\n")
        self.n = len(self.raw_lines)
        self.pos = 0

    def _indent_of(self, idx: int) -> int:
        line = self.raw_lines[idx]
        return len(line) - len(line.lstrip(" "))

    def _is_blank_or_comment(self, idx: int) -> bool:
        stripped = self.raw_lines[idx].lstrip(" \t")
        return not stripped or stripped.startswith("#")

    def _skip_ignorable(self) -> None:
        while self.pos < self.n and self._is_blank_or_comment(self.pos):
            self.pos += 1

    def parse_document(self) -> Optional[_YAMLNode]:
        self._skip_ignorable()
        if self.pos >= self.n:
            return None
        # Skip optional YAML document start marker `---`
        stripped = self.raw_lines[self.pos].strip()
        if stripped == "---":
            self.pos += 1
            self._skip_ignorable()
            if self.pos >= self.n:
                return None
        indent = self._indent_of(self.pos)
        node = self._parse_block(indent)
        self._skip_ignorable()
        if self.pos < self.n:
            raise AriaSnapshotError(
                f"Unexpected indentation at line {self.pos + 1}"
            )
        return node

    def _parse_block(self, indent: int) -> Optional[_YAMLNode]:
        self._skip_ignorable()
        if self.pos >= self.n:
            return None
        cur_indent = self._indent_of(self.pos)
        if cur_indent < indent:
            return None
        line = self.raw_lines[self.pos]
        rest = line[cur_indent:]
        if rest == "-" or rest.startswith("- ") or rest.startswith("-\t"):
            return self._parse_seq(cur_indent)
        return self._parse_map_or_scalar(cur_indent)

    def _parse_seq(self, indent: int) -> _Seq:
        start_line = self.pos + 1
        items: List[Any] = []
        while True:
            self._skip_ignorable()
            if self.pos >= self.n:
                break
            cur_indent = self._indent_of(self.pos)
            if cur_indent != indent:
                break
            line = self.raw_lines[self.pos]
            rest = line[cur_indent:]
            if not (rest == "-" or rest.startswith("- ") or rest.startswith("-\t")):
                break
            item_line_idx = self.pos
            after_dash = rest[1:]
            spaces = len(after_dash) - len(after_dash.lstrip(" \t"))
            content = after_dash[spaces:]
            content_col = cur_indent + 1 + spaces  # 0-based column of item content
            self.pos += 1

            stripped_content = _strip_comment(content)
            if not stripped_content:
                # Item value is on subsequent indented line(s)
                self._skip_ignorable()
                if self.pos < self.n and self._indent_of(self.pos) > indent:
                    child = self._parse_block(self._indent_of(self.pos))
                    items.append(child if child is not None else _Scalar(None, False, item_line_idx + 1, content_col + 1))
                else:
                    items.append(_Scalar(None, False, item_line_idx + 1, content_col + 1))
                continue

            # Block scalar right after `-`, e.g. `- |` or `- >`
            bh = _BLOCK_HEADER_RE.match(content.strip()) or _BLOCK_HEADER_ALT_RE.match(content.strip())
            if bh:
                val = self._parse_block_scalar(indent, bh)
                items.append(_Scalar(val, True, item_line_idx + 1, content_col + 1))
                continue

            # Parse inline content (could be scalar or compact mapping)
            node = self._parse_inline_item(
                item_line_idx, content_col, content, seq_indent=indent
            )
            items.append(node)
        return _Seq(items, start_line, indent + 1)

    def _parse_block_scalar(self, parent_indent: int, match: re.Match) -> str:
        style = match.group(1)
        g2, g3 = match.group(2) or "", match.group(3) or ""
        chomp = g2 if g2 in ("+", "-") else (g3 if g3 in ("+", "-") else "")
        explicit_str = g2 if g2.isdigit() else (g3 if g3.isdigit() else "")
        explicit_indent = int(explicit_str) if explicit_str else 0

        block_lines: List[str] = []
        block_indent: Optional[int] = (
            parent_indent + explicit_indent if explicit_indent else None
        )

        while self.pos < self.n:
            raw = self.raw_lines[self.pos]
            if not raw.strip():
                block_lines.append("")
                self.pos += 1
                continue
            cur = self._indent_of(self.pos)
            if block_indent is None:
                if cur <= parent_indent:
                    break
                block_indent = cur
            elif cur < block_indent:
                break
            block_lines.append(raw[block_indent:])
            self.pos += 1

        # Separate trailing empty lines for chomping
        trailing_empty = 0
        while block_lines and block_lines[-1] == "":
            block_lines.pop()
            trailing_empty += 1

        if not block_lines:
            if chomp == "+":
                return "\n" * trailing_empty
            return ""

        if style == "|":
            body = "\n".join(block_lines)
        else:
            # Folded `>`: single newlines between non-indented lines fold to space
            parts: List[str] = []
            for idx, ln in enumerate(block_lines):
                if idx == 0:
                    parts.append(ln)
                elif ln == "":
                    parts.append("\n")
                elif block_lines[idx - 1] == "":
                    parts.append(ln)
                elif ln.startswith((" ", "\t")) or block_lines[idx - 1].startswith((" ", "\t")):
                    parts.append("\n" + ln)
                else:
                    parts.append(" " + ln)
            body = "".join(parts)

        if chomp == "-":
            return body
        if chomp == "+":
            return body + "\n" * (trailing_empty + 1)
        return body + "\n"

    def _split_key_value(
        self, line_idx: int, col0: int, text: str
    ) -> Optional[Tuple[_Scalar, str, int]]:
        """If `text` (at 0-based `col0` of `line_idx`) is a YAML mapping entry
        `key: rest`, return `(key_scalar, rest_after_colon, colon_col0 + 1)`.
        Otherwise return None."""
        raw_line = self.raw_lines[line_idx]
        line_no = line_idx + 1
        if text.startswith("'"):
            key_val, end = _decode_single_quoted(text, line_no, col0 + 1, raw_line)
            after = text[end:]
            ws = len(after) - len(after.lstrip(" \t"))
            rem = after[ws:]
            if rem.startswith(":") and (len(rem) == 1 or rem[1] in (" ", "\t")):
                colon_pos = col0 + end + ws
                return (
                    _Scalar(key_val, True, line_no, col0 + 1),
                    rem[1:],
                    colon_pos + 1,
                )
            return None
        if text.startswith('"'):
            key_val, end = _decode_double_quoted(text, line_no, col0 + 1, raw_line)
            after = text[end:]
            ws = len(after) - len(after.lstrip(" \t"))
            rem = after[ws:]
            if rem.startswith(":") and (len(rem) == 1 or rem[1] in (" ", "\t")):
                colon_pos = col0 + end + ws
                return (
                    _Scalar(key_val, True, line_no, col0 + 1),
                    rem[1:],
                    colon_pos + 1,
                )
            return None
        cleaned = _strip_comment(text)
        colon_idx = _find_plain_colon(cleaned)
        if colon_idx < 0:
            return None
        raw_key = cleaned[:colon_idx].rstrip(" \t")
        key_val = _parse_plain_scalar(raw_key)
        # Keep raw rest after the colon from the original `text` so positions stay exact.
        return (
            _Scalar(key_val, False, line_no, col0 + 1),
            text[colon_idx + 1 :],
            col0 + colon_idx + 1,
        )

    def _parse_map_value(
        self,
        line_idx: int,
        after_colon: str,
        after_colon_col0: int,
        map_indent: int,
        *,
        in_compact_map: bool,
    ) -> Any:
        raw_line = self.raw_lines[line_idx]
        line_no = line_idx + 1
        ws = len(after_colon) - len(after_colon.lstrip(" \t"))
        val_text = after_colon[ws:]
        val_col0 = after_colon_col0 + ws

        stripped = _strip_comment(val_text)
        if not stripped:
            self._skip_ignorable()
            if self.pos < self.n:
                nxt_indent = self._indent_of(self.pos)
                nxt_rest = self.raw_lines[self.pos][nxt_indent:]
                # In YAML, a sequence nested as a map value may be at the same
                # indent as the map key (indentless sequence) or indented deeper.
                is_seq = (
                    nxt_rest == "-"
                    or nxt_rest.startswith("- ")
                    or nxt_rest.startswith("-\t")
                )
                if nxt_indent > map_indent or (is_seq and nxt_indent == map_indent):
                    child = self._parse_block(nxt_indent)
                    if child is not None:
                        return child
            return _Scalar(None, False, line_no, val_col0 + 1)

        # Block scalar value (`key: |` or `key: >`)
        bh = _BLOCK_HEADER_RE.match(val_text.strip()) or _BLOCK_HEADER_ALT_RE.match(val_text.strip())
        if bh:
            val = self._parse_block_scalar(map_indent, bh)
            return _Scalar(val, True, line_no, val_col0 + 1)

        # Quoted scalar value
        if val_text.startswith("'"):
            decoded, _ = _decode_single_quoted(val_text, line_no, val_col0 + 1, raw_line)
            return _Scalar(decoded, True, line_no, val_col0 + 1)
        if val_text.startswith('"'):
            decoded, _ = _decode_double_quoted(val_text, line_no, val_col0 + 1, raw_line)
            return _Scalar(decoded, True, line_no, val_col0 + 1)

        # Reject nested mapping inside compact mapping (`- heading: a:`)
        if in_compact_map:
            nested_colon = _find_plain_colon(stripped)
            if nested_colon >= 0:
                err_col = val_col0 + 1  # 1-based column of nested mapping start
                raise AriaSnapshotError(
                    f"Nested mappings are not allowed in compact mappings at line {line_no}, column {err_col}:\n\n"
                    f"{raw_line}\n{' ' * (err_col - 1)}^\n"
                )

        # Plain scalar (with optional indented plain continuation lines)
        parts = [stripped]
        while self.pos < self.n:
            if self._is_blank_or_comment(self.pos):
                # Peek ahead: if next non-blank line is an indented continuation, keep scanning
                look = self.pos
                while look < self.n and self._is_blank_or_comment(look):
                    look += 1
                if look >= self.n or self._indent_of(look) <= map_indent:
                    break
                nxt_line = self.raw_lines[look][self._indent_of(look) :]
                if (
                    nxt_line == "-"
                    or nxt_line.startswith("- ")
                    or nxt_line.startswith("-\t")
                    or _find_plain_colon(_strip_comment(nxt_line)) >= 0
                ):
                    break
                self.pos = look
                parts.append(_strip_comment(nxt_line))
                self.pos += 1
                continue
            cur_ind = self._indent_of(self.pos)
            if cur_ind <= map_indent:
                break
            nxt_line = self.raw_lines[self.pos][cur_ind:]
            if (
                nxt_line == "-"
                or nxt_line.startswith("- ")
                or nxt_line.startswith("-\t")
                or _find_plain_colon(_strip_comment(nxt_line)) >= 0
            ):
                break
            parts.append(_strip_comment(nxt_line))
            self.pos += 1

        joined = " ".join(parts)
        return _Scalar(_parse_plain_scalar(joined), False, line_no, val_col0 + 1)

    def _parse_inline_item(
        self, line_idx: int, col0: int, content: str, *, seq_indent: int
    ) -> _YAMLNode:
        raw_line = self.raw_lines[line_idx]
        line_no = line_idx + 1
        kv = self._split_key_value(line_idx, col0, content)
        if kv is not None:
            key_scalar, after_colon, after_col0 = kv
            val = self._parse_map_value(
                line_idx,
                after_colon,
                after_col0,
                col0,
                in_compact_map=True,
            )
            entries: List[Tuple[_Scalar, Any]] = [(key_scalar, val)]
            # Additional map entries aligned at `col0` belong to the same map
            while True:
                self._skip_ignorable()
                if self.pos >= self.n or self._indent_of(self.pos) != col0:
                    break
                next_line_idx = self.pos
                next_text = self.raw_lines[next_line_idx][col0:]
                if next_text == "-" or next_text.startswith("- ") or next_text.startswith("-\t"):
                    break
                next_kv = self._split_key_value(next_line_idx, col0, next_text)
                if next_kv is None:
                    break
                self.pos += 1
                k2, ac2, ac2_col0 = next_kv
                v2 = self._parse_map_value(
                    next_line_idx, ac2, ac2_col0, col0, in_compact_map=False
                )
                entries.append((k2, v2))
            return _Map(entries, line_no, col0 + 1)

        # Inline scalar
        if content.startswith("'"):
            decoded, _ = _decode_single_quoted(content, line_no, col0 + 1, raw_line)
            return _Scalar(decoded, True, line_no, col0 + 1)
        if content.startswith('"'):
            decoded, _ = _decode_double_quoted(content, line_no, col0 + 1, raw_line)
            return _Scalar(decoded, True, line_no, col0 + 1)

        stripped = _strip_comment(content)
        parts = [stripped]
        while self.pos < self.n:
            if self._is_blank_or_comment(self.pos):
                break
            cur_ind = self._indent_of(self.pos)
            if cur_ind <= seq_indent:
                break
            nxt_text = self.raw_lines[self.pos][cur_ind:]
            if (
                nxt_text == "-"
                or nxt_text.startswith("- ")
                or nxt_text.startswith("-\t")
                or _find_plain_colon(_strip_comment(nxt_text)) >= 0
            ):
                break
            parts.append(_strip_comment(nxt_text))
            self.pos += 1
        joined = " ".join(parts)
        return _Scalar(_parse_plain_scalar(joined), False, line_no, col0 + 1)

    def _parse_map_or_scalar(self, indent: int) -> _YAMLNode:
        line_idx = self.pos
        raw_line = self.raw_lines[line_idx]
        text = raw_line[indent:]
        kv = self._split_key_value(line_idx, indent, text)
        if kv is None:
            self.pos += 1
            if text.startswith("'"):
                decoded, _ = _decode_single_quoted(text, line_idx + 1, indent + 1, raw_line)
                return _Scalar(decoded, True, line_idx + 1, indent + 1)
            if text.startswith('"'):
                decoded, _ = _decode_double_quoted(text, line_idx + 1, indent + 1, raw_line)
                return _Scalar(decoded, True, line_idx + 1, indent + 1)
            return _Scalar(_parse_plain_scalar(_strip_comment(text)), False, line_idx + 1, indent + 1)

        entries: List[Tuple[_Scalar, Any]] = []
        while True:
            self._skip_ignorable()
            if self.pos >= self.n or self._indent_of(self.pos) != indent:
                break
            cur_idx = self.pos
            cur_text = self.raw_lines[cur_idx][indent:]
            if cur_text == "-" or cur_text.startswith("- ") or cur_text.startswith("-\t"):
                break
            cur_kv = self._split_key_value(cur_idx, indent, cur_text)
            if cur_kv is None:
                break
            self.pos += 1
            k, ac, ac_col0 = cur_kv
            v = self._parse_map_value(cur_idx, ac, ac_col0, indent, in_compact_map=False)
            entries.append((k, v))
        return _Map(entries, line_idx + 1, indent + 1)


# ── KeyParser (verbatim port of Playwright's KeyParser) ─────────────────────

class _KeyParser:
    def __init__(self, text: str) -> None:
        self._input = text
        self._pos = 0
        self._length = len(text)

    @classmethod
    def parse(cls, text: str, *, pretty_errors: bool = True) -> Dict[str, Any]:
        try:
            return cls(text)._parse()
        except _KeyParseError as e:
            if pretty_errors:
                msg = f"{e.message}:\n\n{text}\n{' ' * e.pos}^\n"
            else:
                msg = e.message
            raise AriaSnapshotError(msg) from None

    def _peek(self) -> str:
        return self._input[self._pos] if self._pos < self._length else ""

    def _next(self) -> Optional[str]:
        if self._pos < self._length:
            ch = self._input[self._pos]
            self._pos += 1
            return ch
        return None

    def _eof(self) -> bool:
        return self._pos >= self._length

    def _is_whitespace(self) -> bool:
        return not self._eof() and self._peek().isspace()

    def _skip_whitespace(self) -> None:
        while self._is_whitespace():
            self._pos += 1

    def _throw_error(self, message: str, offset: int = 0) -> None:
        raise _KeyParseError(message, offset or self._pos)

    def _read_identifier(self, kind: str) -> str:
        if self._eof():
            self._throw_error(f"Unexpected end of input when expecting {kind}")
        start = self._pos
        while not self._eof() and self._peek().isascii() and self._peek().isalpha():
            self._pos += 1
        return self._input[start : self._pos]

    def _read_string(self) -> str:
        out: List[str] = []
        escaped = False
        while not self._eof():
            ch = self._next()
            assert ch is not None
            if escaped:
                out.append(ch)
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                return "".join(out)
            else:
                out.append(ch)
        self._throw_error("Unterminated string")
        return ""  # unreachable

    def _read_regex(self) -> Dict[str, str]:
        out: List[str] = []
        escaped = False
        inside_class = False
        while not self._eof():
            ch = self._next()
            assert ch is not None
            if escaped:
                out.append(ch)
                escaped = False
            elif ch == "\\":
                escaped = True
                out.append(ch)
            elif ch == "/" and not inside_class:
                return {"pattern": "".join(out)}
            elif ch == "[":
                inside_class = True
                out.append(ch)
            elif ch == "]" and inside_class:
                inside_class = False
                out.append(ch)
            else:
                out.append(ch)
        self._throw_error("Unterminated regex")
        return {"pattern": ""}  # unreachable

    def _read_string_or_regex(self) -> Any:
        ch = self._peek()
        if ch == '"':
            self._next()
            return normalize_whitespace(self._read_string())
        if ch == "/":
            self._next()
            return self._read_regex()
        return None

    def _read_attributes(self, result: Dict[str, Any]) -> None:
        while True:
            self._skip_whitespace()
            if self._peek() == "[":
                self._next()
                self._skip_whitespace()
                error_pos = self._pos
                flag_name = self._read_identifier("attribute")
                self._skip_whitespace()
                flag_value = ""
                if self._peek() == "=":
                    self._next()
                    self._skip_whitespace()
                    error_pos = self._pos
                    while self._peek() != "]" and not self._is_whitespace() and not self._eof():
                        ch = self._next()
                        if ch is not None:
                            flag_value += ch
                self._skip_whitespace()
                if self._peek() != "]":
                    self._throw_error("Expected ]")
                self._next()
                self._apply_attribute(result, flag_name, flag_value or "true", error_pos)
            else:
                break

    def _assert(self, cond: bool, message: str, pos: int) -> None:
        if not cond:
            self._throw_error(message or "Assertion error", pos)

    def _apply_attribute(
        self, node: Dict[str, Any], key: str, value: str, error_pos: int
    ) -> None:
        if key == "checked":
            self._assert(
                value in ("true", "false", "mixed"),
                'Value of "checked" attribute must be a boolean or "mixed"',
                error_pos,
            )
            node["checked"] = True if value == "true" else (False if value == "false" else "mixed")
            return
        if key == "disabled":
            self._assert(
                value in ("true", "false"),
                'Value of "disabled" attribute must be a boolean',
                error_pos,
            )
            node["disabled"] = value == "true"
            return
        if key == "expanded":
            self._assert(
                value in ("true", "false"),
                'Value of "expanded" attribute must be a boolean',
                error_pos,
            )
            node["expanded"] = value == "true"
            return
        if key == "active":
            self._assert(
                value in ("true", "false"),
                'Value of "active" attribute must be a boolean',
                error_pos,
            )
            node["active"] = value == "true"
            return
        if key == "invalid":
            self._assert(
                value in ("true", "false", "grammar", "spelling"),
                'Value of "invalid" attribute must be a boolean, "grammar" or "spelling"',
                error_pos,
            )
            node["invalid"] = True if value == "true" else (False if value == "false" else value)
            return
        if key == "level":
            try:
                num = float(value)
                if math.isnan(num):
                    raise ValueError
            except ValueError:
                self._assert(False, 'Value of "level" attribute must be a number', error_pos)
                return
            node["level"] = int(num) if num.is_integer() else num
            return
        if key == "pressed":
            self._assert(
                value in ("true", "false", "mixed"),
                'Value of "pressed" attribute must be a boolean or "mixed"',
                error_pos,
            )
            node["pressed"] = True if value == "true" else (False if value == "false" else "mixed")
            return
        if key == "required":
            self._assert(
                value in ("true", "false"),
                'Value of "required" attribute must be a boolean',
                error_pos,
            )
            node["required"] = value == "true"
            return
        if key == "selected":
            self._assert(
                value in ("true", "false"),
                'Value of "selected" attribute must be a boolean',
                error_pos,
            )
            node["selected"] = value == "true"
            return
        self._assert(False, f"Unsupported attribute [{key}]", error_pos)

    def _parse(self) -> Dict[str, Any]:
        self._skip_whitespace()
        role = self._read_identifier("role")
        self._skip_whitespace()
        name = self._read_string_or_regex()
        if name is None:
            name = ""
        result: Dict[str, Any] = {"kind": "role", "role": role, "name": name}
        self._read_attributes(result)
        self._skip_whitespace()
        if not self._eof():
            self._throw_error("Unexpected input")
        return result


# ── Tree conversion (exact port of parseAriaSnapshot) ───────────────────────

def _js_scalar_str(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val)


def parse_aria_snapshot(text: str, *, pretty_errors: bool = True) -> Dict[str, Any]:
    """Parse Playwright Aria snapshot YAML into an `AriaTemplateNode` dict.

    Raises `AriaSnapshotError` with Playwright's exact message on any syntax or
    schema error.
    """
    if not isinstance(text, str):
        raise AriaSnapshotError(
            'Aria snapshot must be a YAML sequence, elements starting with " -"'
        )
    doc = _YamlParser(text).parse_document()
    if not isinstance(doc, _Seq):
        raise AriaSnapshotError(
            'Aria snapshot must be a YAML sequence, elements starting with " -"'
        )

    def convert_seq(container: Dict[str, Any], seq: _Seq) -> None:
        for item in seq.items:
            if isinstance(item, _Scalar) and isinstance(item.value, str):
                child = _KeyParser.parse(item.value, pretty_errors=pretty_errors)
                container.setdefault("children", []).append(child)
                continue
            if isinstance(item, _Map):
                convert_map(container, item)
                continue
            raise AriaSnapshotError("Sequence items should be strings or maps")

    def convert_map(container: Dict[str, Any], mapping: _Map) -> None:
        for key, value in mapping.items:
            container.setdefault("children", [])
            if not (isinstance(key, _Scalar) and isinstance(key.value, str)):
                raise AriaSnapshotError("Only string keys are supported")
            key_str = key.value
            if key_str == "text":
                if not (isinstance(value, _Scalar) and isinstance(value.value, str)):
                    raise AriaSnapshotError("Text value should be a string")
                container["children"].append(
                    {"kind": "text", "text": text_value(value.value)}
                )
                continue
            if key_str == "/children":
                if not (
                    isinstance(value, _Scalar)
                    and isinstance(value.value, str)
                    and value.value in ("contain", "equal", "deep-equal")
                ):
                    raise AriaSnapshotError(
                        'Strict value should be "contain", "equal" or "deep-equal"'
                    )
                container["containerMode"] = value.value
                continue
            if key_str.startswith("/"):
                if not (isinstance(value, _Scalar) and isinstance(value.value, str)):
                    raise AriaSnapshotError("Property value should be a string")
                props = container.setdefault("props", {})
                props[key_str[1:]] = text_value(value.value)
                continue

            child_node = _KeyParser.parse(key_str, pretty_errors=pretty_errors)
            if isinstance(value, _Scalar):
                if not isinstance(value.value, (str, int, float, bool)):
                    raise AriaSnapshotError(
                        "Node value should be a string or a sequence"
                    )
                node_copy = dict(child_node)
                node_copy["children"] = [
                    {"kind": "text", "text": text_value(_js_scalar_str(value.value))}
                ]
                container["children"].append(node_copy)
                continue
            if isinstance(value, _Seq):
                container["children"].append(child_node)
                convert_seq(child_node, value)
                continue
            raise AriaSnapshotError("Map values should be strings or sequences")

    fragment: Dict[str, Any] = {"kind": "role", "role": "fragment"}
    convert_seq(fragment, doc)
    children = fragment.get("children") or []
    mode = fragment.get("containerMode")
    if len(children) == 1 and (not mode or mode == "contain"):
        return children[0]
    return fragment


# ── YAML renderer (port of renderAriaSnapshotAsYaml in injected.js) ─────────

_CTRL_NEEDS_QUOTE_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_COLON_WS_RE = re.compile(r"[\n:](?:\s|$)")
_WS_HASH_RE = re.compile(r"\s#")
_LEAD_SPECIAL_RE = re.compile(r"""^[&*\],?!>|@"'#%]""")
_BRACE_TICK_RE = re.compile(r"[{}`]")
_INF_NAN_RE = re.compile(r"^[-+]?\.(?:inf|nan)$", re.IGNORECASE)
_YAML_KEYWORDS = frozenset(
    ("y", "n", "yes", "no", "true", "false", "on", "off", "null", "~")
)
_ESCAPE_VAL_RE = re.compile(r'[\\"\x00-\x1f\x7f-\x9f]')


def _is_js_number(text: str) -> bool:
    s = text.strip()
    if not s:
        return True
    try:
        float(s)
        return True
    except ValueError:
        return False


def _yaml_string_needs_quotes(s: str) -> bool:
    if not s:
        return True
    if s[0].isspace() or s[-1].isspace():
        return True
    if _CTRL_NEEDS_QUOTE_RE.search(s):
        return True
    if s.startswith("-"):
        return True
    if _COLON_WS_RE.search(s):
        return True
    if _WS_HASH_RE.search(s):
        return True
    if "\n" in s or "\r" in s:
        return True
    if _LEAD_SPECIAL_RE.search(s):
        return True
    if _BRACE_TICK_RE.search(s):
        return True
    if s.startswith("["):
        return True
    if _is_js_number(s) or s.lower() in _YAML_KEYWORDS:
        return True
    if _INF_NAN_RE.match(s):
        return True
    return False


def _yaml_escape_key(s: str) -> str:
    if not _yaml_string_needs_quotes(s):
        return s
    return "'" + s.replace("'", "''") + "'"


def _yaml_escape_value(s: str) -> str:
    if not _yaml_string_needs_quotes(s):
        return s
    table = {
        "\\": "\\\\",
        '"': '\\"',
        chr(0x08): "\\b",  # YAML \b BS
        chr(0x0C): "\\f",  # YAML \f FF
        "\n": "\\n",
        "\r": "\\r",
        "\t": "\\t",
    }

    def _repl(m: re.Match) -> str:
        c = m.group(0)
        if c in table:
            return table[c]
        return "\\x%02x" % ord(c)

    return '"' + _ESCAPE_VAL_RE.sub(_repl, s) + '"'


def render_aria_snapshot_as_yaml(snapshot: List[Dict[str, Any]]) -> str:
    """Render an `ariaSnapshotJSON` node list into Playwright's YAML format."""
    lines: List[str] = []

    def visit_text(text: str, depth: int) -> None:
        escaped = _yaml_escape_value(text)
        if escaped:
            lines.append("  " * depth + "- text: " + escaped)

    def create_key(node: Dict[str, Any]) -> str:
        key = str(node.get("role") or "")
        name = node.get("name")
        if isinstance(name, str) and name and len(name) <= 900:
            key += " " + json.dumps(name, ensure_ascii=False)
        checked = node.get("checked")
        if checked == "mixed":
            key += " [checked=mixed]"
        elif checked is True:
            key += " [checked]"
        if node.get("disabled"):
            key += " [disabled]"
        if node.get("expanded"):
            key += " [expanded]"
        if node.get("active"):
            key += " [active]"
        invalid = node.get("invalid")
        if invalid in ("grammar", "spelling"):
            key += f" [invalid={invalid}]"
        elif invalid is True:
            key += " [invalid]"
        level = node.get("level")
        if level:
            key += f" [level={level}]"
        pressed = node.get("pressed")
        if pressed == "mixed":
            key += " [pressed=mixed]"
        elif pressed is True:
            key += " [pressed]"
        if node.get("required"):
            key += " [required]"
        if node.get("selected") is True:
            key += " [selected]"
        if node.get("ariaHidden"):
            key += " [aria-hidden]"
        ref = node.get("ref")
        if ref:
            key += f" [ref={ref}]"
            if node.get("cursor") == "pointer":
                key += " [cursor=pointer]"
        box = node.get("box")
        if isinstance(box, dict):
            key += f" [box={box.get('x')},{box.get('y')},{box.get('width')},{box.get('height')}]"
        return key

    def visit(node: Dict[str, Any], depth: int) -> None:
        if node.get("role") == "text":
            visit_text(str(node.get("text") or ""), depth)
            return
        escaped_key = "  " * depth + "- " + _yaml_escape_key(create_key(node))
        props: List[Tuple[str, str]] = []
        if node.get("url") is not None:
            props.append(("url", str(node["url"])))
        if node.get("baseURI") is not None:
            props.append(("baseURI", str(node["baseURI"])))
        if node.get("placeholder") is not None:
            props.append(("placeholder", str(node["placeholder"])))
        has_text = "text" in node and node["text"] is not None
        children = node.get("children") or []
        if not has_text and not props and not children:
            lines.append(escaped_key)
        elif has_text and not props:
            lines.append(escaped_key + ": " + _yaml_escape_value(str(node["text"])))
        else:
            lines.append(escaped_key + ":")
            for pname, pval in props:
                lines.append("  " * (depth + 1) + f"- /{pname}: " + _yaml_escape_value(pval))
            if has_text:
                visit_text(str(node["text"]), depth + 1)
            else:
                for child in children:
                    if isinstance(child, str):
                        visit_text(child, depth + 1)
                    elif isinstance(child, dict):
                        visit(child, depth + 1)

    for node in snapshot or ():
        if isinstance(node, dict):
            visit(node, 0)
    return "\n".join(lines)
