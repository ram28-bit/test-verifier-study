"""Run every mutant through all verification tiers.

For each mutant: apply the patch to a scratch crate, ``cargo build --release``,
then run Tier 1 (existing tests), Tier 2 (differential fuzzing, all budget
checkpoints from one campaign) and Tier 3 (Kani, where a validated harness
covers the mutated function). Results are appended to

    runs/<run_id>/mutant_results.jsonl        one row per mutant (resumable)
    runs/<run_id>/verification_telemetry.jsonl  one row per (mutant, check)
    runs/<run_id>/llm_ledger.json             one-time LLM token usage
    runs/<run_id>/run_meta.json               config + tool versions
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from actor_harness.cli_runner import Executor, OracleConfig
from actor_harness.config import ExperimentConfig
from actor_harness.dataset import BuildError, ToolMissingError, UtilityTask, cargo_build, load_test_cases
from actor_harness.filter_corpus import BaselineEntry, load_manifest, tool_versions
from actor_harness.llm import LlmClient, LlmLedger, PromptTemplate
from actor_harness.models import CliInvocation
from actor_harness.workspace import PatchError, Workspace
from analysis.cost_tracker import CostTracker
from fault_injection.models import MutantRecord, read_records

from .diff_fuzzer import (
    DiffFuzzer,
    FuzzCorpus,
    builtin_seeds,
    derive_checks,
    generate_llm_seeds,
    load_seed_file,
    merge_flags,
    minimize_counterexample,
    parse_getopt,
    parse_help_flags,
)
from .existing_tests import run_tier1
from .models import CheckResult
from .symbolic_kani import KaniHarness, kani_available, load_harness, run_tier3, validate_harness_on_baseline

log = logging.getLogger(__name__)

SeedProvider = Callable[[BaselineEntry], list[CliInvocation]]


def default_seed_provider(cfg: ExperimentConfig, llm: LlmClient | None, ledger: LlmLedger) -> SeedProvider:
    """Built-in seeds + CLI flags from ``--help`` and C ``getopt`` + cached/LLM seeds."""
    oracle = OracleConfig.from_benchmark(cfg.benchmark)

    def provide(entry: BaselineEntry) -> list[CliInvocation]:
        c_text = "\n".join(
            p.read_text(encoding="utf-8", errors="replace") for p in sorted(Path(entry.c_src).rglob("*.c"))
        )
        with Executor(oracle) as ex:
            help_res = ex.execute(entry.c_bin, CliInvocation.make(["--help"]))
        help_text = (help_res.stdout + help_res.stderr).decode("utf-8", "replace")
        flags = merge_flags(parse_help_flags(help_text), parse_getopt(c_text))
        seeds = builtin_seeds(flags)
        cache = cfg.resolve(cfg.paths.cache_dir) / "fuzz_seeds" / f"{entry.name}.json"
        if llm is not None:
            template = PromptTemplate.load(cfg.resolve(cfg.paths.prompts_dir) / "cli_differential_fuzz_grammar_gen.txt")
            seeds += generate_llm_seeds(
                llm, template, utility=entry.name, help_text=help_text[:6000], c_main_source=c_text[:8000],
                cache_path=cache, ledger=ledger,
            )
        elif cache.exists():
            seeds += load_seed_file(cache)
        return seeds

    return provide


def evaluate_repo(
    cfg: ExperimentConfig,
    entry: BaselineEntry,
    mutants: Sequence[MutantRecord],
    *,
    seed_provider: SeedProvider,
    on_row: Callable[[dict[str, Any], list[tuple[MutantRecord, CheckResult]]], None],
    skip_ids: set[str] = frozenset(),  # type: ignore[assignment]
) -> None:
    """Evaluate all ``mutants`` of one repository; calls ``on_row`` after each mutant."""
    todo = [m for m in mutants if m.mutant_id not in skip_ids]
    if not todo:
        return
    v = cfg.verifiers
    oracle = OracleConfig.from_benchmark(cfg.benchmark)
    crate = Path(entry.rust_crate)
    task = UtilityTask(entry.name, crate.parent, Path(entry.c_src), crate, Path(entry.tests_dir))
    cases = load_test_cases(task)

    corpus = FuzzCorpus(seed_provider(entry), v.tier2_diff_fuzz) if v.tier2_diff_fuzz.enabled else None
    max_inputs = max(v.tier2_diff_fuzz.input_budgets)
    harness: KaniHarness | None = None
    if v.tier3_symbolic_kani.enabled:
        harness = load_harness(cfg.resolve(cfg.paths.kani_harness_dir), entry.name)

    fuzzer = DiffFuzzer(entry.c_bin, corpus, oracle) if corpus else None
    try:
        with Workspace(crate) as ws:
            if harness is not None and harness.baseline_validated is None and kani_available():
                validate_harness_on_baseline(ws, harness, v.tier3_symbolic_kani)
            for m in todo:
                row, checks = _evaluate_mutant(cfg, ws, m, cases, oracle, fuzzer, harness, max_inputs)
                on_row(row, [(m, c) for c in checks])
    finally:
        if fuzzer:
            fuzzer.close()


def _evaluate_mutant(cfg, ws: Workspace, m: MutantRecord, cases, oracle, fuzzer: DiffFuzzer | None, harness, max_inputs):
    v = cfg.verifiers
    row: dict[str, Any] = {"mutant": m.to_dict(include_patch=False), "build_ok": False, "build_ms": None,
                           "checks": [], "counterexample": None, "error": None}
    checks: list[CheckResult] = []
    try:
        ws.apply(m.patch_diff)
    except PatchError as exc:
        row["error"] = f"patch_failed: {exc}"
        return row, checks
    try:
        try:
            rust_bin, build = cargo_build(ws.root, ws.target_dir, extra_args=cfg.benchmark.cargo_extra_args,
                                          timeout=cfg.benchmark.rust_build_timeout_sec)
        except (BuildError, ToolMissingError) as exc:
            row["error"] = f"build_failed: {exc}"
            return row, checks
        row["build_ok"], row["build_ms"] = True, build.wall_ms

        if v.tier1_existing_tests.enabled:
            checks.append(run_tier1(ws, rust_bin, cases, oracle_cfg=oracle, cargo_extra_args=cfg.benchmark.cargo_extra_args,
                                    timeout_sec=v.tier1_existing_tests.timeout_sec))
        if fuzzer is not None:
            t2 = v.tier2_diff_fuzz
            trace = fuzzer.run_campaign(rust_bin, max_inputs, t2.max_wall_clock_sec)
            checks.extend(derive_checks(trace, t2))
            if trace.counterexample is not None:
                small = minimize_counterexample(trace.counterexample, lambda inv: fuzzer.diverges(rust_bin, inv) is not None)
                div = fuzzer.diverges(rust_bin, small) or trace.divergence
                row["counterexample"] = {
                    "invocation": small.to_dict(),
                    "original_size_bytes": trace.counterexample.size_bytes(),
                    "minimized_size_bytes": small.size_bytes(),
                    "divergence": div.to_dict() if div else None,
                    "catch_index": trace.catch_index,
                }
        if v.tier3_symbolic_kani.enabled:
            checks.append(run_tier3(ws, harness, m.target_file, m.function, v.tier3_symbolic_kani))
        row["checks"] = [c.to_dict() for c in checks]
        return row, checks
    finally:
        ws.revert()


# --------------------------------------------------------------------------- #
# whole-study runner
# --------------------------------------------------------------------------- #


def _repo_worker(args):
    cfg, entry, mutants, skip, llm_model_enabled = args
    ledger = LlmLedger()
    rows: list[tuple[dict, list[tuple[MutantRecord, CheckResult]]]] = []
    evaluate_repo(cfg, entry, mutants, seed_provider=default_seed_provider(cfg, None, ledger),
                  on_row=lambda r, c: rows.append((r, c)), skip_ids=skip)
    return rows, ledger.to_json()


def read_done_ids(results_path: Path) -> set[str]:
    done: set[str] = set()
    if results_path.exists():
        for line in results_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                done.add(json.loads(line)["mutant"]["mutant_id"])
    return done


def run_study(
    cfg: ExperimentConfig,
    run_id: str,
    *,
    only: Sequence[str] | None = None,
    max_mutants_per_repo: int | None = None,
    jobs: int = 1,
    llm: LlmClient | None = None,
) -> Path:
    """Evaluate the whole mutant corpus; returns the run directory."""
    run_dir = cfg.resolve(cfg.paths.runs_dir) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    results_path = run_dir / "mutant_results.jsonl"
    manifest = load_manifest(cfg.resolve(cfg.paths.baseline_manifest))
    mutants_dir = cfg.resolve(cfg.paths.mutants_dir)
    ledger = LlmLedger.load(run_dir / "llm_ledger.json")
    tracker = CostTracker(run_dir / "verification_telemetry.jsonl", cfg.cost_model)
    done = read_done_ids(results_path)

    meta_path = run_dir / "run_meta.json"
    if not meta_path.exists():
        meta_path.write_text(json.dumps({
            "run_id": run_id, "tool_versions": tool_versions(),
            "config": _config_to_jsonable(cfg), "jobs": jobs,
        }, indent=2, default=str) + "\n", encoding="utf-8")

    def write(row: dict, pairs: list[tuple[MutantRecord, CheckResult]]) -> None:
        row = {"run_id": run_id, **row}
        with open(results_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
        for mrec, check in pairs:
            tracker.record(mrec, check)

    work = []
    for entry in manifest.accepted:
        if only and entry.name not in only:
            continue
        muts = read_records(mutants_dir, entry.name)
        if max_mutants_per_repo:
            muts = muts[:max_mutants_per_repo]
        work.append((entry, muts))

    if jobs <= 1:
        provider = default_seed_provider(cfg, llm, ledger)
        for entry, muts in work:
            log.info("evaluating %s (%d mutants)", entry.name, len(muts))
            evaluate_repo(cfg, entry, muts, seed_provider=provider, on_row=write, skip_ids=done)
            ledger.save(run_dir / "llm_ledger.json")
    else:
        if llm is not None:
            log.warning("LLM seed generation is disabled with --jobs > 1; pre-generate seeds with --jobs 1 first")
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            for rows, ledger_json in pool.map(_repo_worker, [(cfg, e, m, done, False) for e, m in work]):
                for row, pairs in rows:
                    write(row, pairs)
                for rec in LlmLedger.from_json(ledger_json).records:
                    ledger.records.append(rec)
        ledger.save(run_dir / "llm_ledger.json")

    ledger.save(run_dir / "llm_ledger.json")
    tracker.finalize(ledger)
    return run_dir


def _config_to_jsonable(cfg: ExperimentConfig) -> dict:
    d = dataclasses.asdict(cfg)
    d["root"] = str(cfg.root)
    return d
