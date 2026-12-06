"""Materialise the labelled fault corpus.

For every test-passing translation in the baseline manifest this module

1. collects candidate faults (``cargo-mutants`` + the semantic injector),
2. drops faults on lines no baseline test executes (coverage filter),
3. drops faults that do not apply cleanly or do not compile
   (``cargo build --release`` must succeed: only *semantic* faults survive),
4. writes ``data/mutants/<repo>/<mutant_id>.patch`` plus ``metadata.jsonl``.

Candidates are generated with a small oversampling factor so that, after the
filters remove some, the configured per-category quota can still be met.
The kept mutants are the first ``quota`` survivors in the deterministic
sampling order, so results are reproducible for a given seed and toolchain.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from actor_harness.cli_runner import OracleConfig
from actor_harness.config import ExperimentConfig
from actor_harness.dataset import BuildError, CliTestCase, cargo_build, load_test_cases, UtilityTask
from actor_harness.filter_corpus import BaselineEntry
from actor_harness.llm import LlmClient, LlmLedger
from actor_harness.workspace import PatchError, Workspace

from . import cargo_mutants_runner
from .coverage import CoverageProvider, LlvmCovProvider, NullCoverage, is_covered
from .models import MutantRecord, write_records
from .semantic_mutator import SemanticMutator

log = logging.getLogger(__name__)

OVERSAMPLE = 4

BuildFn = Callable[[Workspace], None]
CargoMutantsFn = Callable[[Path, str, int, int], tuple[list[MutantRecord], int]]


@dataclass
class RepoReport:
    repo: str
    candidates: int = 0
    dropped_uncovered: int = 0
    dropped_patch_failed: int = 0
    dropped_not_compiling: int = 0
    kept: int = 0
    kept_by_category: dict[str, int] = field(default_factory=dict)
    coverage_checked: bool = False
    notes: list[str] = field(default_factory=list)


class CorpusBuilder:
    def __init__(
        self,
        cfg: ExperimentConfig,
        *,
        coverage: CoverageProvider | None = None,
        build_fn: BuildFn | None = None,
        cargo_mutants_fn: CargoMutantsFn | None = None,
        llm: LlmClient | None = None,
        ledger: LlmLedger | None = None,
        llm_per_category: int = 0,
    ):
        self.cfg = cfg
        self.coverage = coverage or (
            LlvmCovProvider(OracleConfig.from_benchmark(cfg.benchmark), cfg.benchmark.cargo_extra_args)
            if cfg.fault_injection.filter_uncovered_lines
            else NullCoverage()
        )
        self.build_fn = build_fn or self._default_build
        self.cargo_mutants_fn = cargo_mutants_fn or self._default_cargo_mutants
        self.llm, self.ledger, self.llm_per_category = llm, ledger, llm_per_category

    # -- defaults ----------------------------------------------------------- #

    def _default_build(self, ws: Workspace) -> None:
        cargo_build(ws.root, ws.target_dir, extra_args=self.cfg.benchmark.cargo_extra_args,
                    timeout=self.cfg.benchmark.rust_build_timeout_sec)

    @staticmethod
    def _default_cargo_mutants(crate: Path, repo: str, k: int, seed: int) -> tuple[list[MutantRecord], int]:
        return cargo_mutants_runner.generate(crate, repo, max_mutants=k, seed=seed)

    # -- main entry --------------------------------------------------------- #

    def build_repo(self, entry: BaselineEntry, cases: Sequence[CliTestCase] | None = None) -> tuple[list[MutantRecord], RepoReport]:
        fi = self.cfg.fault_injection
        crate = Path(entry.rust_crate)
        report = RepoReport(entry.name)
        if cases is None:
            cases = load_test_cases(UtilityTask(entry.name, crate.parent, Path(entry.c_src), crate, Path(entry.tests_dir)))

        candidates: list[MutantRecord] = []
        if fi.max_cargo_mutants_per_repo > 0:
            try:
                cm, skipped = self.cargo_mutants_fn(crate, entry.name, fi.max_cargo_mutants_per_repo * OVERSAMPLE, fi.seed)
                candidates.extend(cm)
                if skipped:
                    report.notes.append(f"{skipped} cargo-mutants mutants had no diff (need cargo-mutants >= 26.2)")
            except Exception as exc:  # tool missing / failure must not abort the whole study
                report.notes.append(f"cargo-mutants unavailable: {exc}")
                log.warning("%s: cargo-mutants unavailable: %s", entry.name, exc)
        sem = SemanticMutator(
            seed=fi.seed,
            per_category=fi.semantic_mutants_per_category * OVERSAMPLE,
            categories=fi.semantic_categories,
            llm=self.llm,
            llm_prompt_path=self.cfg.resolve(self.cfg.paths.prompts_dir) / "c2rust_semantic_fault_injection.txt",
            llm_per_category=self.llm_per_category,
            ledger=self.ledger,
        )
        candidates.extend(sem.generate(crate, entry.name, entry.c_src))
        report.candidates = len(candidates)

        cov = None
        if fi.filter_uncovered_lines:
            try:
                cov = self.coverage.covered_lines(crate, cases)
            except Exception as exc:
                report.notes.append(f"coverage failed: {exc}")
            if cov is None:
                report.notes.append("coverage unavailable: uncovered-line filter NOT applied (covered=null in metadata)")
        report.coverage_checked = cov is not None

        quota: Counter[str] = Counter()
        limits = {c: fi.semantic_mutants_per_category for c in fi.semantic_categories}
        for c in cargo_mutants_runner.CARGO_MUTANTS_CATEGORIES:
            limits[c] = fi.max_cargo_mutants_per_repo  # shared pool, enforced below
        cm_total = 0
        kept: list[MutantRecord] = []

        with Workspace(crate) as ws:
            for rec in candidates:
                is_cm = rec.source == "cargo_mutants"
                if is_cm and cm_total >= fi.max_cargo_mutants_per_repo:
                    continue
                if not is_cm and quota[rec.fault_category] >= limits.get(rec.fault_category, 0):
                    continue
                if cov is not None:
                    rec.covered = is_covered(cov, rec.target_file, rec.line_number, rec.end_line)
                    if not rec.covered:
                        report.dropped_uncovered += 1
                        continue
                try:
                    ws.apply(rec.patch_diff)
                except PatchError:
                    report.dropped_patch_failed += 1
                    continue
                try:
                    self.build_fn(ws)
                    rec.compiles = True
                except BuildError:
                    report.dropped_not_compiling += 1
                    continue
                finally:
                    ws.revert()
                kept.append(rec)
                if is_cm:
                    cm_total += 1
                else:
                    quota[rec.fault_category] += 1

        report.kept = len(kept)
        report.kept_by_category = dict(Counter(r.fault_category for r in kept))
        return kept, report

    def build_all(self, entries: Sequence[BaselineEntry], out_dir: Path, only: Sequence[str] | None = None, progress=None) -> dict[str, RepoReport]:
        reports: dict[str, RepoReport] = {}
        out_dir.mkdir(parents=True, exist_ok=True)
        for entry in entries:
            if only and entry.name not in only:
                continue
            records, report = self.build_repo(entry)
            write_records(records, out_dir, entry.name)
            reports[entry.name] = report
            if progress:
                progress(entry.name, report)
        write_index(out_dir)
        return reports


def write_index(out_dir: Path) -> int:
    """Aggregate every repo's ``metadata.jsonl`` into ``index.jsonl``; returns the count."""
    lines: list[str] = []
    for meta in sorted(out_dir.glob("*/metadata.jsonl")):
        lines.extend(line for line in meta.read_text(encoding="utf-8").splitlines() if line.strip())
    (out_dir / "index.jsonl").write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return len(lines)
