"""Measured subprocess execution (POSIX).

Every external program the study runs (reference binaries, mutated binaries,
``cargo``, ``kani``) goes through :func:`run_process`, so wall-clock time, CPU
time and peak memory are measured identically everywhere.

Design notes
------------
* ``stdout``/``stderr`` are redirected to files, not pipes. A runaway program
  therefore cannot deadlock the harness or exhaust its memory; output is capped
  with ``RLIMIT_FSIZE``.
* The child runs in its own session so a timeout kills the whole process group.
* Per-child resource usage comes from ``os.wait4`` (exact, unlike
  ``RUSAGE_CHILDREN`` deltas which are polluted by earlier children).
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

try:  # POSIX only
    import resource
except ImportError:  # pragma: no cover - non-POSIX platforms are unsupported
    resource = None  # type: ignore[assignment]

DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024 * 1024


@dataclass
class ProcResult:
    returncode: int | None  # None when timed out
    stdout: bytes
    stderr: bytes
    timed_out: bool
    wall_ms: float
    cpu_user_ms: float
    cpu_sys_ms: float
    peak_rss_mb: float | None
    output_truncated: bool = False


class _RusagePopen(subprocess.Popen):
    """Popen that keeps the ``rusage`` returned by ``os.wait4`` for the child."""

    rusage = None

    def _try_wait(self, wait_flags):  # type: ignore[override]
        try:
            pid, status, ru = os.wait4(self.pid, wait_flags)
        except ChildProcessError:
            return (self.pid, 0)
        if pid == self.pid:
            self.rusage = ru
        return (pid, status)


def base_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Deterministic, minimal environment for black-box runs."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LC_ALL": "C",
        "LANG": "C",
        "TZ": "UTC",
        "RUST_BACKTRACE": "0",
    }
    if extra:
        env.update(extra)
    return env


def _limits(max_output_bytes: int):
    def apply() -> None:  # runs in the child between fork and exec
        resource.setrlimit(resource.RLIMIT_FSIZE, (max_output_bytes, max_output_bytes))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    return apply


def run_process(
    argv: Sequence[bytes | str],
    *,
    cwd: str | Path,
    stdin: bytes | None = b"",
    env: Mapping[str, str] | None = None,
    timeout: float = 5.0,
    executable: str | Path | None = None,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    inherit_env: bool = False,
) -> ProcResult:
    """Run ``argv`` and return output plus resource usage.

    ``executable`` lets the caller present a canonical ``argv[0]`` to the
    program while launching a different file (so usage messages do not leak the
    binary's path and C/Rust stderr can be compared byte for byte).
    """
    if resource is None:  # pragma: no cover
        raise RuntimeError("run_process requires a POSIX platform")

    full_env = dict(os.environ) if inherit_env else base_env()
    if env:
        full_env.update(env)

    with tempfile.TemporaryDirectory(prefix="tlv-io-") as io_dir:
        out_path = Path(io_dir) / "stdout"
        err_path = Path(io_dir) / "stderr"
        with open(out_path, "wb") as out_f, open(err_path, "wb") as err_f:
            t0 = time.perf_counter()
            proc = _RusagePopen(
                list(argv),
                executable=str(executable) if executable is not None else None,
                cwd=str(cwd),
                env=full_env,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
                start_new_session=True,
                preexec_fn=_limits(max_output_bytes),
            )
            killed = threading.Event()

            def _kill() -> None:
                killed.set()
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

            timer = threading.Timer(timeout, _kill)
            timer.start()
            try:
                if stdin is not None:
                    try:
                        assert proc.stdin is not None
                        if stdin:
                            proc.stdin.write(stdin)
                        proc.stdin.close()
                    except (BrokenPipeError, OSError):
                        pass  # program exited / closed stdin early: not an error
                proc.wait()
            finally:
                timer.cancel()
            wall_ms = (time.perf_counter() - t0) * 1000.0

        # Reap stragglers (daemonised grandchildren) from the child's session.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

        stdout = out_path.read_bytes()
        stderr = err_path.read_bytes()

    rc = proc.returncode
    timed_out = killed.is_set() and rc == -signal.SIGKILL
    ru = proc.rusage
    if ru is not None:
        rss = ru.ru_maxrss / (1024.0 * 1024.0) if sys.platform == "darwin" else ru.ru_maxrss / 1024.0
        user_ms, sys_ms = ru.ru_utime * 1000.0, ru.ru_stime * 1000.0
    else:  # pragma: no cover - only if wait4 override failed
        rss, user_ms, sys_ms = None, 0.0, 0.0
    truncated = len(stdout) >= max_output_bytes or len(stderr) >= max_output_bytes
    return ProcResult(
        returncode=None if timed_out else rc,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        wall_ms=wall_ms,
        cpu_user_ms=user_ms,
        cpu_sys_ms=sys_ms,
        peak_rss_mb=rss,
        output_truncated=truncated,
    )
