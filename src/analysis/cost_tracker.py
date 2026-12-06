"""Granular verification-cost telemetry.

One JSON line per (mutant, verifier, budget tier) is written to
``runs/<run_id>/verification_telemetry.jsonl``.

Cost model
----------
``cpu_usd = max(wall_s, cpu_user_s + cpu_sys_s) * cpu_core_usd_per_sec``
    A worker core is occupied for the wall-clock time of the check; a
    multi-threaded check that burns more than one core-second per second is
    charged for the CPU actually used.

``amortized_llm_*``
    LLM calls happen once per utility (fuzz-seed grammar, Kani harness) and
    their cost is spread over every mutant checked on that utility. The several
    budget tiers of one fuzz campaign are *alternative* ladder choices, not
    additive checks, so each tier row carries the full per-mutant share.

``total_check_usd = cpu_usd + amortized_llm_usd``
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from actor_harness.config import CostModelConfig
from actor_harness.llm import LlmLedger, usage_cost_usd
from fault_injection.models import MutantRecord
from verifiers.models import VERIFIER_FUZZ, VERIFIER_KANI, CheckResult

#: LLM purpose whose one-time cost is amortised over a verifier's checks.
LLM_PURPOSE_BY_VERIFIER = {VERIFIER_FUZZ: "fuzz_grammar", VERIFIER_KANI: "kani_harness"}


@dataclass
class TelemetryRecord:
    mutant_id: str
    repo_name: str
    fault_category: str
    verifier_name: str
    budget_tier: str
    caught: bool | None
    inputs_to_catch: int | None
    wall_clock_ms: float
    cpu_user_ms: float
    cpu_sys_ms: float
    peak_rss_mb: float | None
    amortized_llm_tokens: float = 0.0
    amortized_llm_usd: float = 0.0
    total_check_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TelemetryRecord:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})


def cpu_usd(wall_ms: float, user_ms: float, sys_ms: float, cost: CostModelConfig) -> float:
    core_seconds = max(wall_ms, user_ms + sys_ms) / 1000.0
    return core_seconds * cost.cpu_core_usd_per_sec


def telemetry_from_check(mutant: MutantRecord, check: CheckResult, cost: CostModelConfig) -> TelemetryRecord:
    rec = TelemetryRecord(
        mutant_id=mutant.mutant_id,
        repo_name=mutant.repo_name,
        fault_category=mutant.fault_category,
        verifier_name=check.verifier,
        budget_tier=check.budget_tier,
        caught=check.caught,
        inputs_to_catch=check.inputs_to_catch,
        wall_clock_ms=check.wall_clock_ms,
        cpu_user_ms=check.cpu_user_ms,
        cpu_sys_ms=check.cpu_sys_ms,
        peak_rss_mb=check.peak_rss_mb,
    )
    rec.total_check_usd = cpu_usd(rec.wall_clock_ms, rec.cpu_user_ms, rec.cpu_sys_ms, cost)
    return rec


def finalize_records(records: list[TelemetryRecord], ledger: LlmLedger, cost: CostModelConfig) -> list[TelemetryRecord]:
    """Fill in the amortised LLM fields and recompute totals."""
    mutants_per: dict[tuple[str, str], set[str]] = defaultdict(set)
    for r in records:
        if r.caught is not None:
            mutants_per[(r.repo_name, r.verifier_name)].add(r.mutant_id)
    for r in records:
        purpose = LLM_PURPOSE_BY_VERIFIER.get(r.verifier_name)
        n = len(mutants_per.get((r.repo_name, r.verifier_name), ()))
        r.amortized_llm_tokens = r.amortized_llm_usd = 0.0
        if purpose and n and r.caught is not None:
            tin, tout = ledger.totals(r.repo_name, purpose)
            r.amortized_llm_tokens = (tin + tout) / n
            r.amortized_llm_usd = usage_cost_usd(tin, tout, cost.llm_input_usd_per_1m, cost.llm_output_usd_per_1m) / n
        r.total_check_usd = cpu_usd(r.wall_clock_ms, r.cpu_user_ms, r.cpu_sys_ms, cost) + r.amortized_llm_usd
    return records


class CostTracker:
    """Append-only telemetry writer with a final amortisation pass."""

    def __init__(self, path: str | Path, cost: CostModelConfig):
        self.path = Path(path)
        self.cost = cost
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, mutant: MutantRecord, check: CheckResult) -> TelemetryRecord:
        rec = telemetry_from_check(mutant, check, self.cost)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec.to_dict()) + "\n")
        return rec

    def load(self) -> list[TelemetryRecord]:
        if not self.path.exists():
            return []
        return [TelemetryRecord.from_dict(json.loads(line)) for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def finalize(self, ledger: LlmLedger) -> list[TelemetryRecord]:
        records = finalize_records(self.load(), ledger, self.cost)
        tmp = self.path.with_suffix(".jsonl.tmp")
        tmp.write_text("".join(json.dumps(r.to_dict()) + "\n" for r in records), encoding="utf-8")
        tmp.replace(self.path)
        return records
