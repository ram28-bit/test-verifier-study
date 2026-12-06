"""Baseline filter: keep only translations that pass 100% of existing tests.

A utility is *accepted* only if all of the following hold:

1. the C reference builds into ``bin_c``;
2. the Rust crate builds into ``bin_rust``;
3. the project has at least one CLI test case;
4. ``cargo test --release`` passes (unless explicitly skipped);
5. every CLI test case passes against its expected output (when one exists);
6. every CLI test case is byte-identical to the C reference binary.

Accepted pairs become the ground-truth passing translations into which
controlled faults are injected. Rejected ones are listed with the reason, so
the filter's effect on the corpus is auditable.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .cli_runner import CliOracleRunner, OracleConfig, compare_executions
from .config import ExperimentConfig
from .dataset import (
    BuildError,
    CliTestCase,
    ToolMissingError,
    UtilityTask,
    build_c_reference,
    build_rust_crate,
    discover_tasks,
    load_test_cases,
)
from .models import ExecutionResult
from .proc import run_process

MANIFEST_SCHEMA_VERSION = 1


@dataclass
class BaselineEntry:
    name: str
    c_src: str
    rust_crate: str
    tests_dir: str
    c_bin: str
    rust_bin: str
    n_cli_cases: int
    cargo_test: str  # passed | skipped

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class Rejection:
    name: str
    reason: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class BaselineManifest:
    benchmark: str
    accepted: list[BaselineEntry] = field(default_factory=list)
    rejected: list[Rejection] = field(default_factory=list)
    tool_versions: dict[str, str] = field(default_factory=dict)
    generated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "benchmark": self.benchmark,
            "generated_at": self.generated_at,
            "tool_versions": self.tool_versions,
            "n_accepted": len(self.accepted),
            "n_rejected": len(self.rejected),
            "accepted": [e.to_dict() for e in self.accepted],
            "rejected": [r.to_dict() for r in self.rejected],
        }


# --------------------------------------------------------------------------- #
# existing-test evaluation (shared with the Tier-1 verifier)
# --------------------------------------------------------------------------- #


def case_passes(case: CliTestCase, result: ExecutionResult) -> tuple[bool, str]:
    """Does one execution satisfy the project's own expectations for ``case``?"""
    if result.timed_out:
        return False, "timed out"
    if case.expected_exit_code is not None and result.returncode != case.expected_exit_code:
        return False, f"exit code {result.returncode} != expected {case.expected_exit_code}"
    if case.expected_stdout is not None and result.stdout != case.expected_stdout:
        return False, "stdout differs from expected"
    if case.expected_stderr is not None and result.stderr != case.expected_stderr:
        return False, "stderr differs from expected"
    return True, ""


def run_cargo_test(crate_dir: Path, target_dir: Path, extra_args: list[str], timeout: float):
    """Run ``cargo test --release``; returns the :class:`ProcResult`."""
    if shutil.which("cargo") is None:
        raise ToolMissingError("'cargo' not found on PATH (needed for cargo test)")
    argv = ["cargo", "test", "--release", "--target-dir", str(target_dir), *extra_args]
    return run_process(argv, cwd=crate_dir, stdin=None, timeout=timeout, inherit_env=True, max_output_bytes=256 * 1024 * 1024)


# --------------------------------------------------------------------------- #
# the filter
# --------------------------------------------------------------------------- #


def tool_versions() -> dict[str, str]:
    versions = {"python": platform.python_version(), "platform": platform.platform()}
    for tool, args in (("cc", ["--version"]), ("cargo", ["--version"]), ("rustc", ["--version"])):
        exe = shutil.which(tool)
        if exe:
            try:
                out = subprocess.run([exe, *args], capture_output=True, text=True, timeout=20).stdout
                versions[tool] = out.splitlines()[0].strip() if out else "unknown"
            except (OSError, subprocess.SubprocessError):
                versions[tool] = "unknown"
    return versions


def evaluate_task(
    task: UtilityTask,
    cfg: ExperimentConfig,
    build_root: Path,
    *,
    run_cargo_tests: bool = True,
    timeout_cargo_test: float = 600.0,
) -> BaselineEntry | Rejection:
    """Build and vet one utility; return an accepted entry or a rejection."""
    work = build_root / task.name
    work.mkdir(parents=True, exist_ok=True)
    bench = cfg.benchmark

    try:
        c_bin = build_c_reference(task, work, cc=bench.c_compiler, opt=bench.c_optimization_flag, timeout=bench.c_build_timeout_sec)
    except (BuildError, ToolMissingError) as exc:
        return Rejection(task.name, "c_build_failed", _tail(getattr(exc, "log", "") or str(exc)))
    try:
        rust_bin = build_rust_crate(task, work, extra_args=bench.cargo_extra_args, timeout=bench.rust_build_timeout_sec)
    except (BuildError, ToolMissingError) as exc:
        return Rejection(task.name, "rust_build_failed", _tail(getattr(exc, "log", "") or str(exc)))

    cases = load_test_cases(task)
    if not cases:
        return Rejection(task.name, "no_cli_test_cases", f"no *.json cases under {task.tests_dir}")

    if run_cargo_tests:
        try:
            res = run_cargo_test(task.rust_crate, work / "target_test", bench.cargo_extra_args, timeout_cargo_test)
        except ToolMissingError as exc:
            return Rejection(task.name, "cargo_test_failed", str(exc))
        if res.timed_out or res.returncode != 0:
            return Rejection(task.name, "cargo_test_failed", _tail((res.stdout + res.stderr).decode("utf-8", "replace")))

    oracle_cfg = OracleConfig.from_benchmark(bench)
    with CliOracleRunner(oracle_cfg) as runner:
        for case in cases:
            rust_res = runner.execute(rust_bin, case.invocation)
            ok, why = case_passes(case, rust_res)
            if not ok:
                return Rejection(task.name, "existing_cli_test_failed", f"{case.name}: {why}")
            c_res = runner.execute(c_bin, case.invocation)

            outcome = compare_executions(c_res, rust_res, oracle_cfg)
            if not outcome.equivalent:
                d = outcome.primary_divergence
                return Rejection(task.name, "differs_from_c_reference", f"{case.name}: {d.describe() if d else 'divergence'}")

    return BaselineEntry(
        name=task.name,
        c_src=str(task.c_src),
        rust_crate=str(task.rust_crate),
        tests_dir=str(task.tests_dir),
        c_bin=str(c_bin),
        rust_bin=str(rust_bin),
        n_cli_cases=len(cases),
        cargo_test="passed" if run_cargo_tests else "skipped",
    )


def _tail(text: str, n: int = 600) -> str:
    text = text.strip()
    return text if len(text) <= n else "..." + text[-n:]


def build_baseline_manifest(
    cfg: ExperimentConfig,
    *,
    only: list[str] | None = None,
    run_cargo_tests: bool = True,
    progress=None,
) -> BaselineManifest:
    """Filter the whole benchmark. ``progress(name, result)`` is called per utility."""
    data_dir = cfg.resolve(cfg.benchmark.data_dir)
    build_root = cfg.resolve(cfg.paths.build_dir)
    manifest = BaselineManifest(
        benchmark=cfg.benchmark.name,
        tool_versions=tool_versions(),
        generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    for task in discover_tasks(data_dir):
        if only and task.name not in only:
            continue
        result = evaluate_task(task, cfg, build_root, run_cargo_tests=run_cargo_tests)
        if isinstance(result, BaselineEntry):
            manifest.accepted.append(result)
        else:
            manifest.rejected.append(result)
        if progress:
            progress(task.name, result)
    return manifest


# --------------------------------------------------------------------------- #
# manifest I/O (paths stored relative to the manifest for portability)
# --------------------------------------------------------------------------- #

_PATH_KEYS = ("c_src", "rust_crate", "tests_dir", "c_bin", "rust_bin")


def save_manifest(manifest: BaselineManifest, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = manifest.to_dict()
    base = path.resolve().parent
    for entry in data["accepted"]:
        for key in _PATH_KEYS:
            entry[key] = os.path.relpath(entry[key], base)
    path.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    return path


def load_manifest(path: str | Path) -> BaselineManifest:
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise ValueError(f"unsupported manifest schema_version {data.get('schema_version')!r}")
    base = path.resolve().parent
    manifest = BaselineManifest(
        benchmark=data["benchmark"],
        tool_versions=data.get("tool_versions", {}),
        generated_at=data.get("generated_at", ""),
    )
    for e in data["accepted"]:
        for key in _PATH_KEYS:
            e[key] = str((base / e[key]).resolve())
        manifest.accepted.append(BaselineEntry(**e))
    manifest.rejected = [Rejection(**r) for r in data["rejected"]]
    return manifest
