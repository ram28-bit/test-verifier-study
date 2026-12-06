"""Tier 1 - the project's own test suite.

The mutant is already applied to a :class:`~actor_harness.workspace.Workspace`
and built. The tier runs ``cargo test --release`` and then every existing CLI
test case against the mutated binary, comparing with the *project's* expected
outputs (never with the C binary: that is Tier 2's job).

``caught == False`` means the mutant is a **Silent Test Escape**: the tests lied.

A timeout counts as *caught*: a suite that hangs on a mutant would fail in CI.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from actor_harness.cli_runner import Executor, OracleConfig
from actor_harness.dataset import CliTestCase, ToolMissingError
from actor_harness.filter_corpus import case_passes, run_cargo_test
from actor_harness.workspace import Workspace

from .models import VERIFIER_TESTS, CheckResult


def run_tier1(
    ws: Workspace,
    rust_bin: Path,
    cases: Sequence[CliTestCase],
    *,
    oracle_cfg: OracleConfig,
    cargo_extra_args: Sequence[str] = (),
    timeout_sec: float = 30.0,
    run_cargo_tests: bool = True,
    executor: Executor | None = None,
) -> CheckResult:
    wall = user = sys_ = 0.0
    rss: float | None = None

    def acc(w: float, u: float, s: float, r: float | None) -> None:
        nonlocal wall, user, sys_, rss
        wall, user, sys_ = wall + w, user + u, sys_ + s
        if r is not None:
            rss = r if rss is None else max(rss, r)

    def result(caught: bool, status: str, **kw) -> CheckResult:
        return CheckResult(VERIFIER_TESTS, "suite", caught, status, wall, user, sys_, rss, **kw)

    if run_cargo_tests:
        try:
            res = run_cargo_test(ws.root, ws.target_dir, list(cargo_extra_args), timeout_sec)
        except ToolMissingError:
            return CheckResult(VERIFIER_TESTS, "suite", None, "cargo_missing")
        acc(res.wall_ms, res.cpu_user_ms, res.cpu_sys_ms, res.peak_rss_mb)
        if res.timed_out:
            return result(True, "caught_cargo_test_timeout", details={"by": "cargo test"})
        if res.returncode != 0:
            return result(True, "caught_cargo_test", details={"by": "cargo test"})

    own = executor is None
    ex = executor or Executor(oracle_cfg)
    try:
        for i, case in enumerate(cases, start=1):
            if case.expected_stdout is None and case.expected_exit_code is None and case.expected_stderr is None:
                continue  # case has no expectations: nothing the suite could check
            r = ex.execute(rust_bin, case.invocation)
            acc(r.wall_ms, r.cpu_user_ms, r.cpu_sys_ms, r.peak_rss_mb)
            ok, why = case_passes(case, r)
            if not ok:
                return result(True, "caught_cli_case", inputs_to_catch=i, details={"by": "cli case", "case": case.name, "why": why})
    finally:
        if own:
            ex.close()
    return result(False, "escaped")
