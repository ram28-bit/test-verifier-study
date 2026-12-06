"""Core data models shared by every stage of the study.

All byte payloads (``argv``, ``stdin``, file contents) are held as raw
``bytes``. Nothing in this module ever decodes them to text, because the whole
point of the study is to catch divergences that UTF-8 decoding would hide.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

ArgLike = bytes | str


class InvocationError(ValueError):
    """Raised for an invalid CLI invocation specification."""


def to_bytes(value: ArgLike) -> bytes:
    """Convert an argument to bytes without losing non-UTF-8 content."""
    if isinstance(value, bytes):
        return value
    return os.fsencode(value)


def safe_relative_path(name: str) -> str:
    """Validate a fixture path: relative, no ``..``, no NUL. Returns it normalised."""
    if not name or "\x00" in name:
        raise InvocationError(f"invalid fixture file name {name!r}")
    norm = os.path.normpath(name)
    if os.path.isabs(norm) or norm == ".." or norm.startswith(".." + os.sep):
        raise InvocationError(f"fixture file name must stay inside the work dir: {name!r}")
    return norm


@dataclass(frozen=True)
class CliInvocation:
    """One black-box invocation of a command-line utility.

    The dataclass is frozen and built from tuples so it is hashable and can be
    used as a cache key (the C reference output for an invocation is computed
    once and reused for every mutant).
    """

    argv: tuple[bytes, ...] = ()
    stdin: bytes = b""
    files: tuple[tuple[str, bytes], ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    description: str = ""

    @classmethod
    def make(
        cls,
        argv: Sequence[ArgLike] = (),
        stdin: bytes = b"",
        files: Mapping[str, bytes] | None = None,
        env: Mapping[str, str] | None = None,
        description: str = "",
    ) -> CliInvocation:
        args = tuple(to_bytes(a) for a in argv)
        for a in args:
            if b"\x00" in a:
                raise InvocationError("argv elements cannot contain NUL bytes")
        fl = tuple(sorted((safe_relative_path(k), bytes(v)) for k, v in (files or {}).items()))
        ev = tuple(sorted((str(k), str(v)) for k, v in (env or {}).items()))
        return cls(args, bytes(stdin), fl, ev, description)

    # -- serialisation ------------------------------------------------------ #

    def to_dict(self) -> dict[str, Any]:
        def arg(a: bytes) -> Any:
            try:
                s = a.decode("utf-8")
            except UnicodeDecodeError:
                return {"hex": a.hex()}
            return s

        d: dict[str, Any] = {
            "description": self.description,
            "argv": [arg(a) for a in self.argv],
            "stdin_hex": self.stdin.hex(),
            "files": {k: v.hex() for k, v in self.files},
        }
        if self.env:
            d["env"] = dict(self.env)
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> CliInvocation:
        """Parse the fuzz-seed / test-case schema (see docs/DATA_FORMAT.md)."""
        raw_argv = d.get("argv", [])
        if not isinstance(raw_argv, list):
            raise InvocationError(f"argv must be a list, got {type(raw_argv).__name__}")
        raw_files = d.get("files") or {}
        if not isinstance(raw_files, Mapping):
            raise InvocationError(f"files must be an object, got {type(raw_files).__name__}")
        argv: list[bytes] = []
        for a in raw_argv:
            if isinstance(a, Mapping):
                if "hex" not in a:
                    raise InvocationError(f"argv object needs a 'hex' key: {a!r}")
                argv.append(_hex(a["hex"], "argv.hex"))
            elif isinstance(a, str):
                argv.append(to_bytes(a))
            else:
                raise InvocationError(f"argv elements must be strings or {{'hex': ...}}: {a!r}")
        if "stdin_hex" in d:
            stdin = _hex(d["stdin_hex"], "stdin_hex")
        elif "stdin_text" in d:
            stdin = str(d["stdin_text"]).encode("utf-8")
        else:
            stdin = b""
        files: dict[str, bytes] = {}
        for name, content in raw_files.items():
            if isinstance(content, Mapping):
                if "text" in content:
                    files[name] = str(content["text"]).encode("utf-8")
                elif "hex" in content:
                    files[name] = _hex(content["hex"], f"files.{name}.hex")
                else:
                    raise InvocationError(f"file {name!r}: expected 'text' or 'hex'")
            else:
                files[name] = _hex(content, f"files.{name}")
        return cls.make(argv, stdin, files, d.get("env"), str(d.get("description", "")))

    def fingerprint(self) -> str:
        """Stable short identifier of the invocation content."""
        payload = json.dumps(self.to_dict(), sort_keys=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()[:16]

    def size_bytes(self) -> int:
        return len(self.stdin) + sum(len(a) for a in self.argv) + sum(len(v) for _, v in self.files)


def _hex(value: Any, where: str) -> bytes:
    if not isinstance(value, str):
        raise InvocationError(f"{where}: expected a hex string, got {value!r}")
    try:
        return bytes.fromhex(value)
    except ValueError as exc:
        raise InvocationError(f"{where}: invalid hex string ({exc})") from exc


@dataclass
class ExecutionResult:
    """Everything observed from one execution of one binary."""

    returncode: int | None  # None when the run timed out; negative = killed by signal
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False
    wall_ms: float = 0.0
    cpu_user_ms: float = 0.0
    cpu_sys_ms: float = 0.0
    peak_rss_mb: float | None = None
    fs_hashes: dict[str, str] = field(default_factory=dict)
    output_truncated: bool = False


@dataclass
class DivergenceDetail:
    """Structured description of one observed C-vs-Rust divergence."""

    kind: str  # stdout | stderr | exit_code | fs | timeout
    first_divergent_offset: int | None = None
    c_snippet_hex: str = ""
    rust_snippet_hex: str = ""
    c_exit: int | None = None
    rust_exit: int | None = None
    exit_code_delta: int | None = None
    note: str = ""

    def describe(self) -> str:
        parts = [self.kind]
        if self.first_divergent_offset is not None:
            parts.append(f"first differing byte at offset {self.first_divergent_offset}")
            parts.append(f"C={self.c_snippet_hex or '<end>'} Rust={self.rust_snippet_hex or '<end>'}")
        if self.exit_code_delta is not None:
            parts.append(f"exit C={self.c_exit} Rust={self.rust_exit} (delta {self.exit_code_delta})")
        if self.note:
            parts.append(self.note)
        return "; ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class DifferentialOutcome:
    """Result of comparing one C execution with one Rust execution."""

    stdout_match: bool
    stderr_match: bool
    exit_code_match: bool
    fs_side_effects_match: bool
    equivalent: bool
    inconclusive: bool = False  # both sides timed out: no evidence either way
    divergences: list[DivergenceDetail] = field(default_factory=list)

    @property
    def primary_divergence(self) -> DivergenceDetail | None:
        return self.divergences[0] if self.divergences else None
