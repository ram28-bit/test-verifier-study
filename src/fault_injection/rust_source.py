"""Lightweight, dependency-free Rust source analysis.

This is *not* a full parser. It provides exactly what the regex-guided mutators
need to be safe on real code:

* a **masked** copy of the source in which comments and the *interior* of
  string / char literals are blanked out (same length, newlines preserved), so
  patterns never match inside comments or strings and brackets inside literals
  never confuse delimiter matching;
* balanced ``(...)`` / ``{...}`` matching on the masked text;
* function, loop-body and test-code ranges.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass

_IDENT_CHAR = re.compile(r"[A-Za-z0-9_]")
_RAW_STRING = re.compile(r"(?:b|c)?r(#*)\"")


def _is_ident(ch: str) -> bool:
    return bool(_IDENT_CHAR.match(ch))


def mask_non_code(text: str) -> tuple[str, bytearray]:
    """Return ``(masked, is_code)``.

    ``masked`` has comments and literal interiors replaced by spaces.
    ``is_code[i]`` is 1 when ``text[i]`` is real code (not comment/literal body).
    """
    n = len(text)
    out = list(text)
    code = bytearray(b"\x01") * n

    def blank(a: int, b: int) -> None:
        for k in range(a, b):
            if text[k] != "\n":
                out[k] = " "
            code[k] = 0

    i = 0
    while i < n:
        c = text[i]
        if c == "/" and text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif c == "/" and text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth += 1
                    j += 2
                elif text.startswith("*/", j):
                    depth -= 1
                    j += 2
                else:
                    j += 1
            blank(i, j)
            i = j
        elif c in "rbc" and (i == 0 or not _is_ident(text[i - 1])) and _RAW_STRING.match(text, i):
            m = _RAW_STRING.match(text, i)
            assert m is not None
            closer = '"' + m.group(1)
            end = text.find(closer, m.end())
            end = n if end < 0 else end
            blank(m.end(), end)
            i = min(n, end + len(closer))
        elif c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            j = min(j, n)
            blank(i + 1, j)
            i = j + 1
        elif c == "'":
            if i + 1 < n and text[i + 1] == "\\":
                j = i + 3  # skip the escaped character
                while j < n and text[j] != "'":
                    j += 1
                blank(i + 1, min(j, n))
                i = j + 1
            elif i + 2 < n and text[i + 2] == "'" and text[i + 1] != "'":
                blank(i + 1, i + 2)
                i += 3
            else:  # lifetime or loop label
                i += 1
        else:
            i += 1
    return "".join(out), code


@dataclass(frozen=True)
class FnSpan:
    name: str
    body_start: int  # index of '{'
    body_end: int  # index of matching '}'


class SourceView:
    """Immutable analysed view of one Rust source file."""

    def __init__(self, text: str):
        self.text = text
        self.masked, self.is_code = mask_non_code(text)
        self._line_starts = [0] + [m.end() for m in re.finditer("\n", text)]
        self._functions: list[FnSpan] | None = None
        self._loops: list[tuple[int, int]] | None = None
        self._tests: list[tuple[int, int]] | None = None

    # -- positions ---------------------------------------------------------- #

    def line_col(self, offset: int) -> tuple[int, int]:
        """1-based (line, column) of a character offset."""
        line = bisect.bisect_right(self._line_starts, offset)
        return line, offset - self._line_starts[line - 1] + 1

    # -- delimiter matching ------------------------------------------------- #

    def _match(self, open_idx: int, opener: str, closer: str) -> int | None:
        depth = 0
        m = self.masked
        for k in range(open_idx, len(m)):
            ch = m[k]
            if ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    return k
        return None

    def match_paren(self, open_idx: int) -> int | None:
        """Index of the ``)`` matching the ``(`` at ``open_idx``."""
        return self._match(open_idx, "(", ")")

    def match_brace(self, open_idx: int) -> int | None:
        return self._match(open_idx, "{", "}")

    # -- structure ---------------------------------------------------------- #

    def _body_after(self, start: int) -> tuple[int, int] | None:
        """First ``{ ... }`` after ``start`` at bracket depth 0 (stops at ``;``)."""
        depth = 0
        m = self.masked
        for k in range(start, len(m)):
            ch = m[k]
            if ch in "([":
                depth += 1
            elif ch in ")]":
                depth -= 1
            elif depth == 0 and ch == ";":
                return None
            elif depth == 0 and ch == "{":
                end = self.match_brace(k)
                return (k, end) if end is not None else None
        return None

    @property
    def functions(self) -> list[FnSpan]:
        if self._functions is None:
            spans = []
            for m in re.finditer(r"\bfn\s+([A-Za-z_]\w*)", self.masked):
                body = self._body_after(m.end())
                if body:
                    spans.append(FnSpan(m.group(1), body[0], body[1]))
            self._functions = spans
        return self._functions

    def enclosing_fn(self, offset: int) -> str | None:
        best: FnSpan | None = None
        for f in self.functions:
            if f.body_start <= offset <= f.body_end and (best is None or f.body_start > best.body_start):
                best = f
        return best.name if best else None

    @property
    def loop_bodies(self) -> list[tuple[int, int]]:
        """``(start, end)`` of every ``for`` / ``while`` / ``loop`` body."""
        if self._loops is None:
            loops = []
            for m in re.finditer(r"\b(for|while|loop)\b", self.masked):
                kw = m.group(1)
                if kw == "for":
                    rest = self.masked[m.end() :].lstrip()
                    if rest.startswith("<"):  # higher-ranked trait bound: for<'a>
                        continue
                    stmt_start = max(self.masked.rfind(ch, 0, m.start()) for ch in ";{}")
                    if re.search(r"\bimpl\b", self.masked[stmt_start + 1 : m.start()]):
                        continue  # `impl Trait for Type {`
                body = self._body_after(m.end())
                if body:
                    loops.append(body)
            self._loops = loops
        return self._loops

    def innermost_loop(self, offset: int) -> tuple[int, int] | None:
        best = None
        for s, e in self.loop_bodies:
            if s < offset < e and (best is None or s > best[0]):
                best = (s, e)
        return best

    @property
    def test_ranges(self) -> list[tuple[int, int]]:
        """Ranges covered by ``#[cfg(test)]`` items and ``#[test]`` functions."""
        if self._tests is None:
            ranges = []
            for m in re.finditer(r"#\s*\[\s*(?:cfg\s*\(\s*test\s*\)|test)\s*\]", self.masked):
                body = self._body_after(m.end())
                if body:
                    ranges.append((m.start(), body[1]))
            self._tests = ranges
        return self._tests

    def in_test_code(self, offset: int) -> bool:
        return any(s <= offset <= e for s, e in self.test_ranges)

    def calls(self, name_pattern: str, *, method: bool):
        """Yield ``(match_start, open_paren, close_paren)`` for calls.

        ``method=True`` matches ``.name(`` (match starts at the dot);
        otherwise a bare/path call ``name(`` not preceded by ``.`` or an
        identifier character.
        """
        if method:
            rx = re.compile(r"\.\s*(?:" + name_pattern + r")\s*\(")
        else:
            rx = re.compile(r"(?<![\w.])(?:" + name_pattern + r")\s*\(")
        for m in rx.finditer(self.masked):
            if not self.is_code[m.start()]:
                continue
            if not method and re.search(r"\bfn\s+$", self.masked[: m.start()]):
                continue  # a function *definition*, not a call
            open_idx = m.end() - 1
            close_idx = self.match_paren(open_idx)
            if close_idx is not None:
                yield m.start(), open_idx, close_idx
