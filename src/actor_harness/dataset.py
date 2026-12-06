"""ACToR benchmark loader and build helpers.

Expected on-disk layout (one directory per utility, see docs/DATA_FORMAT.md)::

    data/actor_bench/<utility>/
        c_src/          original C source + Makefile / CMakeLists.txt (or bare *.c)
        rust_crate/     candidate Rust translation (Cargo.toml, src/, ...)
        tests/          existing project tests: CLI cases as *.json (+ fixtures)

If your copy of the benchmark uses another layout, adapt :func:`discover_tasks`
and :func:`load_test_cases`; nothing else in the code base depends on it.
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from .models import CliInvocation, InvocationError
from .proc import ProcResult, run_process


class BuildError(RuntimeError):
    """A C or Rust build failed."""

    def __init__(self, message: str, log: str = ""):
        super().__init__(message)
        self.log = log


class ToolMissingError(RuntimeError):
    """A required external tool (cargo, make, ...) is not installed."""


@dataclass(frozen=True)
class UtilityTask:
    name: str
    root: Path
    c_src: Path
    rust_crate: Path
    tests_dir: Path


@dataclass
class CliTestCase:
    """One existing project CLI test: an invocation plus expected behaviour."""

    name: str
    invocation: CliInvocation
    expected_stdout: bytes | None = None
    expected_stderr: bytes | None = None
    expected_exit_code: int | None = None


# --------------------------------------------------------------------------- #
# discovery
# --------------------------------------------------------------------------- #


def discover_tasks(data_dir: str | Path) -> list[UtilityTask]:
    """Find every utility directory containing ``c_src`` and ``rust_crate``."""
    data_dir = Path(data_dir)
    if not data_dir.is_dir():
        raise FileNotFoundError(f"benchmark data directory not found: {data_dir}")
    tasks = []
    for child in sorted(p for p in data_dir.iterdir() if p.is_dir()):
        c_src, crate = child / "c_src", child / "rust_crate"
        if c_src.is_dir() and (crate / "Cargo.toml").is_file():
            tasks.append(UtilityTask(child.name, child, c_src, crate, child / "tests"))
    return tasks


def load_task(data_dir: str | Path, name: str) -> UtilityTask:
    for t in discover_tasks(data_dir):
        if t.name == name:
            return t
    raise KeyError(f"utility {name!r} not found under {data_dir}")


# --------------------------------------------------------------------------- #
# test cases
# --------------------------------------------------------------------------- #


def _case_from_dict(d: dict, base: Path, default_name: str) -> CliTestCase:
    inv = CliInvocation.from_dict(d)
    name = str(d.get("name") or default_name)

    def expected(key: str) -> bytes | None:
        if f"{key}_hex" in d:
            return bytes.fromhex(d[f"{key}_hex"])
        if f"{key}_text" in d:
            return str(d[f"{key}_text"]).encode("utf-8")
        if f"{key}_file" in d:
            return (base / d[f"{key}_file"]).read_bytes()
        return None

    code = d.get("expected_exit_code")
    if code is not None and (isinstance(code, bool) or not isinstance(code, int)):
        raise InvocationError(f"{name}: expected_exit_code must be an integer")
    return CliTestCase(name, inv, expected("expected_stdout"), expected("expected_stderr"), code)


def load_test_cases(task: UtilityTask) -> list[CliTestCase]:
    """Load CLI test cases from ``tests/**/*.json`` (one case or a list per file)."""
    cases: list[CliTestCase] = []
    if not task.tests_dir.is_dir():
        return cases
    for path in sorted(task.tests_dir.rglob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        items = raw if isinstance(raw, list) else [raw]
        for i, item in enumerate(items):
            default = path.relative_to(task.tests_dir).with_suffix("").as_posix()
            if len(items) > 1:
                default += f"#{i}"
            cases.append(_case_from_dict(item, path.parent, default))
    return cases


# --------------------------------------------------------------------------- #
# building
# --------------------------------------------------------------------------- #

_ELF_MAGICS = (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe")


def is_native_executable(path: Path) -> bool:
    if not path.is_file() or not os.access(path, os.X_OK):
        return False
    try:
        with open(path, "rb") as fh:
            return fh.read(4) in _ELF_MAGICS
    except OSError:
        return False


def _native_executables(root: Path) -> set[Path]:
    return {p for p in root.rglob("*") if is_native_executable(p)}


def _run_checked(argv: Sequence[str], cwd: Path, timeout: float, what: str) -> ProcResult:
    if shutil.which(argv[0]) is None:
        raise ToolMissingError(f"'{argv[0]}' not found on PATH (needed to {what})")
    res = run_process(list(argv), cwd=cwd, stdin=None, timeout=timeout, inherit_env=True, max_output_bytes=256 * 1024 * 1024)
    if res.timed_out:
        raise BuildError(f"{what}: timed out after {timeout:.0f}s")
    if res.returncode != 0:
        log = (res.stdout + res.stderr).decode("utf-8", "replace")
        raise BuildError(f"{what}: exit status {res.returncode}", log)
    return res


def build_c_reference(
    task: UtilityTask,
    out_dir: str | Path,
    *,
    cc: str = "cc",
    opt: str = "-O2",
    timeout: float = 300.0,
) -> Path:
    """Compile the C utility into ``<out_dir>/bin_c`` and return its path.

    Strategy: a ``Makefile`` is run with ``CC``/``CFLAGS`` overridden; a
    ``CMakeLists.txt`` is configured and built; otherwise every ``*.c`` file is
    compiled and linked together. The build happens in a scratch copy, so the
    benchmark's source directory is never modified.
    """
    out_dir = Path(out_dir)
    src = out_dir / "c_build"
    if src.exists():
        shutil.rmtree(src)
    shutil.copytree(task.c_src, src)
    dest = out_dir / "bin_c"
    dest.unlink(missing_ok=True)

    before = _native_executables(src)
    if (src / "Makefile").is_file() or (src / "makefile").is_file():
        _run_checked(["make", f"CC={cc}", f"CFLAGS={opt}"], src, timeout, f"build C utility {task.name} with make")
    elif (src / "CMakeLists.txt").is_file():
        _run_checked(
            ["cmake", "-S", ".", "-B", "_cmake", f"-DCMAKE_C_COMPILER={cc}", f"-DCMAKE_C_FLAGS={opt}", "-DCMAKE_BUILD_TYPE=Release"],
            src, timeout, f"configure {task.name} with cmake",
        )
        _run_checked(["cmake", "--build", "_cmake"], src, timeout, f"build C utility {task.name} with cmake")
    else:
        sources = sorted(str(p.relative_to(src)) for p in src.rglob("*.c"))
        if not sources:
            raise BuildError(f"{task.name}: no Makefile, CMakeLists.txt or .c files in {task.c_src}")
        incs = sorted({f"-I{p.parent.relative_to(src) or '.'}" for p in src.rglob("*.h")})
        _run_checked([cc, opt, "-o", "bin_c", *incs, *sources, "-lm"], src, timeout, f"compile C utility {task.name}")

    produced = sorted(_native_executables(src) - before)
    named = [p for p in produced if p.name in (task.name, "bin_c")]
    pick = (named or produced or [None])[0]
    if pick is None:
        raise BuildError(f"{task.name}: C build produced no executable")
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pick, dest)
    return dest


def parse_cargo_artifact_messages(stdout: str | bytes, prefer: str | None = None) -> Path | None:
    """Extract the built binary path from ``cargo build --message-format=json`` output."""
    text = stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else stdout
    found: list[tuple[str, Path]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("reason") != "compiler-artifact" or not msg.get("executable"):
            continue
        target = msg.get("target", {})
        if "bin" in target.get("kind", []):
            found.append((target.get("name", ""), Path(msg["executable"])))
    if not found:
        return None
    if prefer:
        for name, path in found:
            if name == prefer:
                return path
    return found[-1][1]


def cargo_build(
    crate_dir: str | Path,
    target_dir: str | Path,
    *,
    extra_args: Iterable[str] = (),
    timeout: float = 900.0,
    prefer_bin: str | None = None,
) -> tuple[Path, ProcResult]:
    """``cargo build --release`` and return the produced binary plus timing data."""
    if shutil.which("cargo") is None:
        raise ToolMissingError("'cargo' not found on PATH (needed to build Rust crates)")
    argv = ["cargo", "build", "--release", "--message-format=json", "--target-dir", str(target_dir), *extra_args]
    res = run_process(argv, cwd=crate_dir, stdin=None, timeout=timeout, inherit_env=True, max_output_bytes=512 * 1024 * 1024)
    if res.timed_out:
        raise BuildError(f"cargo build timed out after {timeout:.0f}s in {crate_dir}")
    if res.returncode != 0:
        raise BuildError(f"cargo build failed in {crate_dir}", res.stderr.decode("utf-8", "replace"))
    binary = parse_cargo_artifact_messages(res.stdout, prefer_bin)
    if binary is None:
        raise BuildError(f"cargo build produced no binary target in {crate_dir}")
    return binary, res


def build_rust_crate(
    task: UtilityTask,
    out_dir: str | Path,
    *,
    extra_args: Iterable[str] = (),
    timeout: float = 900.0,
) -> Path:
    """Build the task's Rust crate and return the path to ``bin_rust``."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    binary, _ = cargo_build(task.rust_crate, out_dir / "target", extra_args=extra_args, timeout=timeout, prefer_bin=task.name)
    dest = out_dir / "bin_rust"
    shutil.copy2(binary, dest)
    return dest
