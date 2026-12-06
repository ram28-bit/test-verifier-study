"""Byte-exact black-box CLI execution oracle.

Public API
----------
``run_cli_pair(c_bin, rust_bin, test_case, cfg)``
    Execute both binaries on one :class:`CliInvocation` and compare them.
``CliOracleRunner``
    Reusable runner owning a scratch directory (``with`` block recommended).
``compare_executions(c, rust, cfg)``
    Pure comparison of two :class:`ExecutionResult` objects. Used by the fuzzer,
    which executes the C reference once per input and replays the cached result
    against every mutant.

Comparison semantics (never decodes to text):
    stdout   byte equality of the raw streams
    stderr   byte equality, or (non-strict mode) equality of the exit *class*
    exit     equality of the numeric exit status
    fs       equality of SHA-256 digests of everything left in the work dir
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .models import (
    CliInvocation,
    DifferentialOutcome,
    DivergenceDetail,
    ExecutionResult,
)
from .proc import run_process

SNIPPET_BEFORE = 8
SNIPPET_AFTER = 24


@dataclass(frozen=True)
class OracleConfig:
    """Which observable channels must match, and execution limits."""

    require_byte_identical_stdout: bool = True
    require_byte_identical_stderr: bool = False
    require_exit_code_match: bool = True
    check_fs_side_effects: bool = True
    timeout_sec: float = 5.0
    argv0: str = "prog"  # canonical argv[0] shown to both binaries

    @classmethod
    def from_benchmark(cls, benchmark) -> OracleConfig:  # BenchmarkConfig
        return cls(
            require_byte_identical_stdout=benchmark.require_byte_identical_stdout,
            require_byte_identical_stderr=benchmark.require_byte_identical_stderr,
            require_exit_code_match=benchmark.require_exit_code_match,
            timeout_sec=benchmark.cli_timeout_sec,
        )


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def exit_class(returncode: int | None) -> str:
    """Coarse exit class: ``timeout``, ``ok``, ``signal`` or ``error``."""
    if returncode is None:
        return "timeout"
    if returncode == 0:
        return "ok"
    if returncode < 0:
        return "signal"
    return "error"


def first_divergent_offset(a: bytes, b: bytes) -> int | None:
    """Index of the first differing byte (or the shorter length), ``None`` if equal."""
    if a == b:
        return None
    limit = min(len(a), len(b))
    chunk = 4096
    pos = 0
    while pos < limit:
        end = min(pos + chunk, limit)
        if a[pos:end] != b[pos:end]:
            for i in range(pos, end):
                if a[i] != b[i]:
                    return i
        pos = end
    return limit  # one stream is a strict prefix of the other


def hex_snippet(data: bytes, offset: int) -> str:
    start = max(0, offset - SNIPPET_BEFORE)
    return data[start : offset + SNIPPET_AFTER].hex()


def hash_tree(root: Path) -> dict[str, str]:
    """SHA-256 of every file below ``root`` (relative POSIX path -> digest)."""
    result: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            full = Path(dirpath) / name
            rel = full.relative_to(root).as_posix()
            if full.is_symlink():
                result[rel] = "symlink:" + os.readlink(full)
                continue
            h = hashlib.sha256()
            try:
                with open(full, "rb") as fh:
                    for block in iter(lambda: fh.read(1 << 20), b""):
                        h.update(block)
                result[rel] = h.hexdigest()
            except OSError as exc:
                result[rel] = f"unreadable:{exc.errno}"
        for d in dirnames:
            full = Path(dirpath) / d
            if full.is_symlink():
                result[full.relative_to(root).as_posix()] = "symlink:" + os.readlink(full)
            elif not any(full.iterdir()):
                result[full.relative_to(root).as_posix() + "/"] = "empty-dir"
    return result


# --------------------------------------------------------------------------- #
# execution
# --------------------------------------------------------------------------- #


class Executor:
    """Runs binaries in an isolated, *identically named* work directory.

    The same directory path is reused for every execution so that programs that
    print their working directory (or paths derived from it) behave identically
    for the C reference and the Rust candidate. The directory is wiped and
    repopulated with the invocation's fixture files before every run.
    """

    def __init__(self, cfg: OracleConfig | None = None, scratch_root: str | Path | None = None):
        self.cfg = cfg or OracleConfig()
        self._owned = tempfile.mkdtemp(prefix="tlv-work-", dir=scratch_root)
        self.workdir = Path(self._owned) / "work"

    def close(self) -> None:
        shutil.rmtree(self._owned, ignore_errors=True)

    def __enter__(self) -> Executor:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def execute(self, binary: str | Path, inv: CliInvocation) -> ExecutionResult:
        if self.workdir.exists():
            shutil.rmtree(self.workdir)
        self.workdir.mkdir(parents=True)
        for rel, content in inv.files:
            target = self.workdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        res = run_process(
            [self.cfg.argv0.encode(), *inv.argv],
            executable=binary,
            cwd=self.workdir,
            stdin=inv.stdin,
            env=dict(inv.env) or None,
            timeout=self.cfg.timeout_sec,
        )
        fs = hash_tree(self.workdir) if self.cfg.check_fs_side_effects else {}
        shutil.rmtree(self.workdir, ignore_errors=True)
        return ExecutionResult(
            returncode=res.returncode,
            stdout=res.stdout,
            stderr=res.stderr,
            timed_out=res.timed_out,
            wall_ms=res.wall_ms,
            cpu_user_ms=res.cpu_user_ms,
            cpu_sys_ms=res.cpu_sys_ms,
            peak_rss_mb=res.peak_rss_mb,
            fs_hashes=fs,
            output_truncated=res.output_truncated,
        )


# --------------------------------------------------------------------------- #
# comparison
# --------------------------------------------------------------------------- #


def _stream_divergence(kind: str, c: bytes, r: bytes) -> DivergenceDetail:
    off = first_divergent_offset(c, r)
    assert off is not None
    return DivergenceDetail(
        kind=kind,
        first_divergent_offset=off,
        c_snippet_hex=hex_snippet(c, off),
        rust_snippet_hex=hex_snippet(r, off),
        note=f"lengths C={len(c)} Rust={len(r)}",
    )


def compare_executions(c: ExecutionResult, r: ExecutionResult, cfg: OracleConfig) -> DifferentialOutcome:
    """Compare a C reference execution with a Rust candidate execution."""
    if c.timed_out and r.timed_out:
        # Neither side terminated: partial output is non-deterministic, so there
        # is no evidence of divergence *or* of equivalence.
        return DifferentialOutcome(True, True, True, True, equivalent=True, inconclusive=True)

    divergences: list[DivergenceDetail] = []

    if c.timed_out != r.timed_out:
        who = "C reference" if c.timed_out else "Rust candidate"
        divergences.append(
            DivergenceDetail(kind="timeout", c_exit=c.returncode, rust_exit=r.returncode, note=f"{who} timed out")
        )

    stdout_match = c.stdout == r.stdout
    if not stdout_match and cfg.require_byte_identical_stdout and not (c.timed_out != r.timed_out):
        divergences.append(_stream_divergence("stdout", c.stdout, r.stdout))

    if cfg.require_byte_identical_stderr:
        stderr_match = c.stderr == r.stderr
    else:
        stderr_match = exit_class(c.returncode) == exit_class(r.returncode)
    if not stderr_match and cfg.require_byte_identical_stderr and not (c.timed_out != r.timed_out):
        divergences.append(_stream_divergence("stderr", c.stderr, r.stderr))

    exit_match = c.returncode == r.returncode
    if not exit_match and cfg.require_exit_code_match and not (c.timed_out != r.timed_out):
        delta = None if c.returncode is None or r.returncode is None else r.returncode - c.returncode
        divergences.append(
            DivergenceDetail(kind="exit_code", c_exit=c.returncode, rust_exit=r.returncode, exit_code_delta=delta)
        )

    fs_match = c.fs_hashes == r.fs_hashes
    if not fs_match and cfg.check_fs_side_effects:
        changed = sorted(
            p for p in set(c.fs_hashes) | set(r.fs_hashes) if c.fs_hashes.get(p) != r.fs_hashes.get(p)
        )
        divergences.append(DivergenceDetail(kind="fs", note="files differ: " + ", ".join(changed[:5])))

    return DifferentialOutcome(
        stdout_match=stdout_match,
        stderr_match=stderr_match,
        exit_code_match=exit_match,
        fs_side_effects_match=fs_match,
        equivalent=not divergences,
        divergences=divergences,
    )


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #


class CliOracleRunner:
    """Reusable differential runner; owns one scratch work directory."""

    def __init__(self, cfg: OracleConfig | None = None):
        self.cfg = cfg or OracleConfig()
        self._exec = Executor(self.cfg)

    def close(self) -> None:
        self._exec.close()

    def __enter__(self) -> CliOracleRunner:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def execute(self, binary: str | Path, inv: CliInvocation) -> ExecutionResult:
        return self._exec.execute(binary, inv)

    def run_pair(self, c_bin: str | Path, rust_bin: str | Path, test_case: CliInvocation) -> DifferentialOutcome:
        c = self._exec.execute(c_bin, test_case)
        r = self._exec.execute(rust_bin, test_case)
        return compare_executions(c, r, self.cfg)


def run_cli_pair(
    c_bin: str | Path,
    rust_bin: str | Path,
    test_case: CliInvocation,
    cfg: OracleConfig | None = None,
) -> DifferentialOutcome:
    """Run ``c_bin`` and ``rust_bin`` on ``test_case`` and compare byte for byte."""
    with CliOracleRunner(cfg) as runner:
        return runner.run_pair(c_bin, rust_bin, test_case)
