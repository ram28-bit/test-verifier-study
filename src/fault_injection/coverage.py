"""Baseline line coverage, used to discard mutants on code no test ever executes.

Coverage is measured on the **baseline** (unmutated) crate while running the
project's own CLI test cases, because for CLI utilities most code is exercised
through the binary rather than through ``cargo test``.

Providers
---------
``LlvmCovProvider``   instruments the release binary with ``cargo-llvm-cov``
                      and replays the CLI cases (preferred).
``tarpaulin``         :func:`parse_tarpaulin_json` parses ``cargo tarpaulin --out Json``
                      reports (covers ``cargo test`` only).
``NullCoverage``      returns ``None`` -> coverage unknown, nothing is filtered.

Both parsers are pure functions and unit-tested without any Rust toolchain.
"""

from __future__ import annotations

import dataclasses
import json
import shlex
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from actor_harness.cli_runner import Executor, OracleConfig
from actor_harness.dataset import CliTestCase, ToolMissingError, parse_cargo_artifact_messages
from actor_harness.proc import run_process

CoverageMap = dict[str, set[int]]  # crate-relative POSIX path -> executed lines


class CoverageProvider(Protocol):
    def covered_lines(self, crate_dir: Path, cases: Sequence[CliTestCase]) -> CoverageMap | None: ...


class NullCoverage:
    def covered_lines(self, crate_dir: Path, cases: Sequence[CliTestCase]) -> CoverageMap | None:
        return None


def _relative(path: str | Sequence[str], crate_dir: Path | None) -> str:
    p = Path(*path) if not isinstance(path, str) else Path(path)
    if crate_dir is not None:
        try:
            return p.resolve().relative_to(crate_dir.resolve()).as_posix()
        except (ValueError, OSError):
            pass
    parts = p.parts
    if "src" in parts:
        return Path(*parts[parts.index("src") :]).as_posix()
    return p.as_posix()


def parse_tarpaulin_json(text: str, crate_dir: Path | None = None) -> CoverageMap:
    """Parse ``cargo tarpaulin --out Json`` output."""
    data = json.loads(text)
    cov: CoverageMap = {}
    for f in data.get("files", []):
        rel = _relative(f["path"], crate_dir)
        for trace in f.get("traces", []):
            hits = (trace.get("stats") or {}).get("Line", 0)
            if hits and hits > 0:
                cov.setdefault(rel, set()).add(int(trace["line"]))
    return cov


def parse_llvm_cov_json(text: str, crate_dir: Path | None = None) -> CoverageMap:
    """Parse the LLVM export JSON written by ``cargo llvm-cov report --json``.

    Segments are ``[line, col, count, has_count, is_region_entry, is_gap]``. A
    segment with a positive count covers every line up to the next segment.
    """
    data = json.loads(text)
    cov: CoverageMap = {}
    for export in data.get("data", []):
        for f in export.get("files", []):
            rel = _relative(f["filename"], crate_dir)
            segs = f.get("segments", [])
            for i, seg in enumerate(segs):
                line, _col, count, has_count, _entry, is_gap = seg[:6]
                if not has_count or is_gap or count <= 0:
                    continue
                nxt = segs[i + 1][0] if i + 1 < len(segs) else line + 1
                last = max(line, nxt - 1) if nxt > line else line
                cov.setdefault(rel, set()).update(range(line, last + 1))
    return cov


def parse_show_env(output: str) -> dict[str, str]:
    """Parse ``cargo llvm-cov show-env --export-prefix`` output into a dict."""
    env: dict[str, str] = {}
    for raw in output.splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[len("export "):]
        if "=" not in line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        parts = shlex.split(value)
        env[key.strip()] = parts[0] if parts else ""
    return env


class LlvmCovProvider:
    """Instrumented replay of the CLI cases using ``cargo-llvm-cov``."""

    def __init__(self, oracle_cfg: OracleConfig, cargo_extra_args: Sequence[str] = (), timeout: float = 900.0):
        self.oracle_cfg = oracle_cfg
        self.extra = list(cargo_extra_args)
        self.timeout = timeout

    def covered_lines(self, crate_dir: Path, cases: Sequence[CliTestCase]) -> CoverageMap | None:
        if shutil.which("cargo") is None:
            raise ToolMissingError("'cargo' not found on PATH")
        probe = run_process(["cargo", "llvm-cov", "--version"], cwd=crate_dir, stdin=None, timeout=60, inherit_env=True)
        if probe.returncode != 0:
            return None  # cargo-llvm-cov not installed -> coverage unknown
        with tempfile.TemporaryDirectory(prefix="tlv-cov-") as tmp:
            scratch = Path(tmp) / crate_dir.name
            shutil.copytree(crate_dir, scratch, ignore=shutil.ignore_patterns("target", ".git"))
            env_res = run_process(
                ["cargo", "llvm-cov", "show-env", "--export-prefix"],
                cwd=scratch, stdin=None, timeout=120, inherit_env=True,
            )
            if env_res.returncode != 0:
                return None
            cov_env = parse_show_env(env_res.stdout.decode("utf-8", "replace"))
            run_process(["cargo", "llvm-cov", "clean", "--workspace"], cwd=scratch, stdin=None, timeout=120, inherit_env=True)
            # The instrumented build honours CARGO_* / RUSTFLAGS from show-env.
            instrumented = self._build_instrumented(scratch, cov_env)
            if instrumented is None:
                return None
            with Executor(self.oracle_cfg) as ex:
                for case in cases:
                    env = dict(case.invocation.env)
                    env.update({k: v for k, v in cov_env.items() if k.startswith("LLVM_")})
                    inv = dataclasses.replace(case.invocation, env=tuple(sorted(env.items())))
                    ex.execute(instrumented, inv)
            report = Path(tmp) / "cov.json"
            rep = run_process(
                ["cargo", "llvm-cov", "report", "--json", "--output-path", str(report)],
                cwd=scratch, stdin=None, timeout=300, env=cov_env, inherit_env=True,
            )
            if rep.returncode != 0 or not report.exists():
                return None
            return parse_llvm_cov_json(report.read_text(encoding="utf-8"), scratch)

    def _build_instrumented(self, scratch: Path, cov_env: dict[str, str]) -> Path | None:
        res = run_process(
            ["cargo", "build", "--release", "--message-format=json", *self.extra],
            cwd=scratch, stdin=None, timeout=self.timeout, env=cov_env, inherit_env=True,
            max_output_bytes=512 * 1024 * 1024,
        )
        if res.returncode != 0:
            return None
        return parse_cargo_artifact_messages(res.stdout)


def is_covered(cov: CoverageMap, rel_file: str, line: int, end_line: int | None) -> bool:
    """Is any line of ``[line, end_line]`` executed in ``rel_file``?"""
    lines = cov.get(rel_file)
    if not lines:
        return False
    return any(ln in lines for ln in range(line, (end_line or line) + 1))
