"""Pareto-optimal verification ladder synthesis.

A *ladder* is an ordered list of stages ``[S_1, ..., S_m]``. A mutant flows
down the ladder and stops at the first stage that catches it.

Two cost computations are provided and cross-checked in the tests:

``expected_cost_formula``   the closed form from the study design,
                            ``E[Cost] = c_1 + (1-p_1) c_2 + (1-p_1)(1-p_2) c_3 + ...``
                            which assumes each stage has one average cost ``c_i``
                            and a conditional catch probability ``p_i``;
``simulate_ladder``         the **empirical** version used for the policy: it
                            replays the measured per-mutant outcomes and costs,
                            so it needs no independence assumption and is exact
                            for the evaluated corpus.

Stages of one verifier family are alternative *budgets* of the same check
(e.g. ``diff_fuzz`` at 50 / 250 / 1000 / 5000 inputs), so a ladder uses at most
one stage per family.

Recall is reported over *all* mutants and over *detectable* mutants (caught by
at least one candidate stage), the latter being immune to equivalent mutants.
"""

from __future__ import annotations

import itertools
import json
import math
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from actor_harness.config import LadderOptimizerConfig
from verifiers.models import VERIFIER_TESTS

SCHEMA_VERSION = "1.0"


@dataclass(frozen=True)
class Stage:
    verifier: str
    budget_tier: str

    @property
    def label(self) -> str:
        return f"{self.verifier}[{self.budget_tier}]"


@dataclass
class StageData:
    """Per-mutant outcome vectors of one stage (aligned on a common mutant index)."""

    stage: Stage
    caught: np.ndarray  # bool
    usd: np.ndarray  # float: cost the stage incurs on each mutant
    ms: np.ndarray


@dataclass
class LadderEval:
    stages: tuple[Stage, ...]
    p_catch: float
    p_catch_detectable: float
    expected_usd: float
    expected_ms: float
    per_stage: list[dict[str, Any]] = field(default_factory=list)


def expected_cost_formula(costs: list[float], catch_probs: list[float]) -> float:
    """``E[Cost] = c_1 + (1-p_1) c_2 + (1-p_1)(1-p_2) c_3 + ...``"""
    total, reach = 0.0, 1.0
    for c, p in zip(costs, catch_probs):
        total += reach * c
        reach *= 1.0 - p
    return total


def build_stage_data(checks: pd.DataFrame) -> tuple[list[StageData], int]:
    """Pivot telemetry into aligned per-stage vectors. Returns ``(stages, n_mutants)``."""
    mutant_ids = sorted(checks["mutant_id"].unique())
    index = {m: i for i, m in enumerate(mutant_ids)}
    n = len(mutant_ids)
    out: list[StageData] = []
    for (verifier, tier), g in checks.groupby(["verifier_name", "budget_tier"]):
        caught, usd, ms = np.zeros(n, bool), np.zeros(n), np.zeros(n)
        for r in g.itertuples():
            i = index[r.mutant_id]
            caught[i] = bool(r.caught) if not pd.isna(r.caught) else False
            usd[i] = r.total_check_usd
            ms[i] = r.wall_clock_ms
        if caught.any() or (usd > 0).any():
            out.append(StageData(Stage(verifier, tier), caught, usd, ms))
    return out, n


def simulate_ladder(order: tuple[StageData, ...], n: int, detectable: np.ndarray) -> LadderEval:
    """Replay measured outcomes down the ladder (empirical expected cost and recall)."""
    alive = np.ones(n, bool)
    total_usd, total_ms = np.zeros(n), np.zeros(n)
    caught_any = np.zeros(n, bool)
    per_stage = []
    for k, sd in enumerate(order, start=1):
        reached = alive.copy()
        total_usd[reached] += sd.usd[reached]
        total_ms[reached] += sd.ms[reached]
        newly = reached & sd.caught
        caught_any |= newly
        alive &= ~sd.caught
        n_det = max(int(detectable.sum()), 1)
        marg_ms = float(sd.ms[reached].sum()) / n
        per_stage.append({
            "order": k, "verifier": sd.stage.verifier, "budget_tier": sd.stage.budget_tier,
            "fraction_of_mutants_reaching": float(reached.mean()),
            "marginal_recall": float(newly.sum()) / n,
            "marginal_recall_detectable": float((newly & detectable).sum()) / n_det,
            "expected_marginal_usd": float(sd.usd[reached].sum()) / n,
            "expected_marginal_ms": marg_ms,
            # None (JSON null) when the stage costs no measurable time; never Infinity.
            "marginal_recall_per_ms": (float(newly.sum()) / n) / marg_ms if marg_ms > 0 else (None if newly.any() else 0.0),
            "conditional_catch_prob": float(newly.sum()) / max(int(reached.sum()), 1),
            "p95_stage_ms": float(np.percentile(sd.ms[reached], 95)) if reached.any() else 0.0,
        })
    return LadderEval(
        tuple(sd.stage for sd in order),
        float(caught_any.mean()),
        float((caught_any & detectable).sum()) / max(int(detectable.sum()), 1),
        float(total_usd.mean()),
        float(total_ms.mean()),
        per_stage,
    )


def enumerate_ladders(stages: list[StageData], max_stages: int, first: str | None = None):
    """Yield every ordered ladder with at most one stage per verifier family."""
    families: dict[str, list[StageData]] = defaultdict(list)
    for s in stages:
        families[s.stage.verifier].append(s)
    fams = sorted(families)
    for k in range(1, min(max_stages, len(fams)) + 1):
        for chosen in itertools.combinations(fams, k):
            for options in itertools.product(*(families[f] for f in chosen)):
                for perm in itertools.permutations(options):
                    if first and perm[0].stage.verifier != first:
                        continue
                    yield perm


def pareto_front(evals: list[LadderEval]) -> list[LadderEval]:
    """Non-dominated ladders: minimise expected USD, maximise recall (detectable)."""
    front = []
    for e in evals:
        dominated = any(
            o.expected_usd <= e.expected_usd and o.p_catch_detectable >= e.p_catch_detectable
            and (o.expected_usd < e.expected_usd or o.p_catch_detectable > e.p_catch_detectable)
            for o in evals
        )
        if not dominated:
            front.append(e)
    # Collapse exact ties (same cost and recall) to the shortest ladder.
    best: dict[tuple[float, float], LadderEval] = {}
    for e in front:
        key = (round(e.expected_usd, 15), round(e.p_catch_detectable, 12))
        if key not in best or len(e.stages) < len(best[key].stages):
            best[key] = e
    return sorted(best.values(), key=lambda e: (e.expected_usd, -e.p_catch_detectable))


def optimize(checks: pd.DataFrame, cfg: LadderOptimizerConfig) -> dict[str, Any]:
    """Compute the Pareto front and the recommended ladder; returns the policy dict."""
    stages, n = build_stage_data(checks)
    if not stages or n == 0:
        raise ValueError("no checks to optimise over")
    union = np.zeros(n, bool)
    for s in stages:
        union |= s.caught
    first = VERIFIER_TESTS if cfg.tests_first else None
    evals = [simulate_ladder(order, n, union) for order in enumerate_ladders(stages, cfg.max_stages, first)]
    if not evals:
        raise ValueError("no admissible ladders (check tests_first / available verifiers)")
    front = pareto_front(evals)
    meeting = [e for e in front if e.p_catch_detectable >= cfg.target_recall - 1e-12]
    if meeting:
        pick, reason = min(meeting, key=lambda e: (e.expected_usd, e.expected_ms)), "cheapest ladder reaching target recall"
    else:
        pick, reason = max(front, key=lambda e: (e.p_catch_detectable, -e.expected_usd)), "target recall unreachable; highest-recall ladder on the front"

    def ladder_json(e: LadderEval) -> dict[str, Any]:
        return {
            "stages": [s.label for s in e.stages],
            "p_catch_all_mutants": e.p_catch,
            "p_catch_detectable": e.p_catch_detectable,
            "expected_total_usd": e.expected_usd,
            "expected_total_wall_ms": e.expected_ms,
        }

    stage_by_label = {s.stage.label: s for s in stages}
    policy_stages = []
    for ps in pick.per_stage:
        sd = stage_by_label[f"{ps['verifier']}[{ps['budget_tier']}]"]
        entry = dict(ps)
        entry["timeout_ms"] = math.ceil(ps["p95_stage_ms"]) if ps["p95_stage_ms"] else 0
        kind, _, val = ps["budget_tier"].partition(":")
        if kind == "inputs":
            entry["max_inputs"] = int(float(val))
        elif kind == "seconds":
            entry["max_seconds"] = float(val)
            entry["timeout_ms"] = int(float(val) * 1000)
        elif kind == "unwind":
            entry["unwind_bound"] = int(float(val))
        policy_stages.append(entry)
    return {
        "schema_version": SCHEMA_VERSION,
        "objective": f"min expected USD s.t. recall on detectable faults >= {cfg.target_recall}",
        "selection_reason": reason,
        "n_mutants": n,
        "n_detectable_mutants": int(union.sum()),
        "recommended_ladder": {
            **ladder_json(pick),
            "stages_detail": policy_stages,
        },
        "pareto_front": [ladder_json(e) for e in front],
        "optimizer": {"target_recall": cfg.target_recall, "max_stages": cfg.max_stages, "tests_first": cfg.tests_first},
    }


def write_policy(policy: dict[str, Any], path: str | Path, run_id: str | None = None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if run_id:
        policy = {**policy, "source_run_id": run_id}
    path.write_text(json.dumps(policy, indent=2) + "\n", encoding="utf-8")
    return path
