import json
import math
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from actor_harness.config import CostModelConfig, LadderOptimizerConfig
from actor_harness.llm import LlmLedger, LlmResponse
from analysis import analyze_study as an
from analysis.cost_tracker import CostTracker, cpu_usd, finalize_records, telemetry_from_check
from analysis.ladder_optimizer import (
    build_stage_data,
    enumerate_ladders,
    expected_cost_formula,
    optimize,
    pareto_front,
    simulate_ladder,
    write_policy,
)
from fault_injection.models import MutantRecord
from verifiers.models import CheckResult

COST = CostModelConfig()


def mutant(i, category="utf8_lossy_coercion", source="semantic_injector", repo="r"):
    return MutantRecord(f"{repo}-{i}", repo, source, category, "src/main.rs", 1, "")


def synthetic_checks():
    """10 mutants with a known outcome pattern.

    tests catch m0..m3 (4); fuzz catches m4..m7 (confirmed escapes), m8 is caught by nothing (equivalent-like),
    m9 caught by kani only. All numbers below are derived by hand in the assertions.
    """
    rows = []
    cats = ["cargo_mutants_operator"] * 4 + ["utf8_lossy_coercion"] * 4 + ["exit_code_or_error_swallowing"] * 2
    for i in range(10):
        m = mutant(i, cats[i], "cargo_mutants" if i < 4 else "semantic_injector")
        rows.append(("t", m, CheckResult("existing_tests", "suite", i < 4, "x", 2000.0, 1500.0, 100.0)))
        for tier, ms, hit in (("inputs:50", 10.0, 4 <= i <= 7), ("inputs:5000", 400.0, 4 <= i <= 7)):
            rows.append(("f", m, CheckResult("diff_fuzz", tier, hit, "x", ms, ms * 0.8, ms * 0.1)))
        rows.append(("k", m, CheckResult("kani", "unwind:16", (i == 9) if i >= 4 else None, "x", 5000.0, 4000.0, 0.0)))
    return rows


def checks_df():
    return pd.DataFrame([telemetry_from_check(m, c, COST).to_dict() for _, m, c in synthetic_checks()]).assign(
        caught=lambda d: d["caught"].astype("boolean"))


def mutants_df():
    return pd.DataFrame([{"mutant_id": f"r-{i}", "repo_name": "r", "source": "cargo_mutants" if i < 4 else "semantic_injector",
                          "fault_category": (["cargo_mutants_operator"] * 4 + ["utf8_lossy_coercion"] * 4 + ["exit_code_or_error_swallowing"] * 2)[i],
                          "build_ok": True, "description": ""} for i in range(10)])


class StatsTests(unittest.TestCase):
    def test_wilson_interval_known_values(self):
        lo, hi = an.wilson_interval(5, 10)
        self.assertAlmostEqual(lo, 0.2366, places=3)
        self.assertAlmostEqual(hi, 0.7634, places=3)
        self.assertEqual(an.wilson_interval(0, 10)[0], 0.0)
        self.assertEqual(an.wilson_interval(10, 10)[1], 1.0)
        self.assertTrue(math.isnan(an.wilson_interval(0, 0)[0]))

    def test_tier_sort_key(self):
        tiers = ["seconds:2", "inputs:5000", "suite", "unwind:16", "inputs:50", "seconds:0.5"]
        self.assertEqual(sorted(tiers, key=an.tier_sort_key),
                         ["suite", "inputs:50", "inputs:5000", "seconds:0.5", "seconds:2", "unwind:16"])


class TableTests(unittest.TestCase):
    def test_table1_hand_computed(self):
        t1 = an.table1(mutants_df(), checks_df()).set_index("fault_class")
        a = t1.loc["ALL FAULTS"]
        self.assertEqual((a.injected_faults, a.caught_by_existing_tests, a.silent_escapes), (10, 4, 6))
        self.assertAlmostEqual(a.test_lying_rate_pct, 60.0)
        # escapes m4..m9; confirmed = caught by another check = m4..m7 (fuzz) + m9 (kani) = 5; m8 undetected
        self.assertEqual((a.confirmed_escapes, a.undetected_by_any_check), (5, 1))
        self.assertAlmostEqual(a.confirmed_lying_rate_pct, 100.0 * 5 / (4 + 5))
        self.assertTrue(a.ci95_low_pct < 60.0 < a.ci95_high_pct)
        self.assertEqual(t1.loc["cargo-mutants (all)"].silent_escapes, 0)
        self.assertEqual(t1.loc["C-to-Rust semantic injector (all)"].silent_escapes, 6)
        self.assertEqual(t1.loc["utf8_lossy_coercion"].silent_escapes, 4)
        self.assertEqual(t1.loc["exit_code_or_error_swallowing"].undetected_by_any_check, 1)
        order = list(t1.index)
        self.assertLess(order.index("cargo_mutants_operator"), order.index("utf8_lossy_coercion"))

    def test_table2_hand_computed(self):
        t2 = an.table2(checks_df())
        g = lambda v, tier, pop: t2[(t2.verifier == v) & (t2.budget_tier == tier) & (t2.population == pop)].iloc[0]
        f_all, f_esc = g("diff_fuzz", "inputs:50", "all mutants"), g("diff_fuzz", "inputs:50", "test escapes")
        self.assertEqual((f_all.n_checks, f_all.detections), (10, 4))
        self.assertEqual((f_esc.n_checks, f_esc.detections), (6, 4))
        self.assertAlmostEqual(f_esc.recall_pct, 100 * 4 / 6)
        self.assertAlmostEqual(f_esc.mean_wall_clock_ms, 10.0)
        k = g("kani", "unwind:16", "test escapes")
        self.assertEqual((k.n_checks, k.n_not_applicable, k.detections), (6, 0, 1))
        k_all = g("kani", "unwind:16", "all mutants")
        self.assertEqual((k_all.n_checks, k_all.n_not_applicable), (6, 4))  # cargo mutants were not applicable
        self.assertEqual(len(t2[(t2.verifier == "existing_tests")]), 1)  # no 'test escapes' view of tests
        self.assertAlmostEqual(f_esc.cost_per_detection_usd, f_esc.mean_cost_per_check_usd * 6 / 4)
        self.assertEqual(list(t2.verifier.drop_duplicates()), ["existing_tests", "diff_fuzz", "kani"])

    def test_table3_ranks_small_counterexamples_and_only_test_escapes(self):
        def row(i, size, caught_by_tests=False):
            return {"mutant": {"mutant_id": f"r-{i}", "repo_name": "r", "fault_category": "utf8_lossy_coercion", "description": "d"},
                    "counterexample": {"invocation": {"argv": ["-n"], "stdin_hex": "ff" * size}, "minimized_size_bytes": size,
                                       "catch_index": 10 + i, "divergence": {"kind": "stdout", "first_divergent_offset": 0, "c_snippet_hex": "ff", "rust_snippet_hex": "efbfbd", "c_exit": 0, "rust_exit": 0}}}

        rows = [row(5, 40), row(6, 1), row(7, 3), row(0, 1)]  # r-0 is caught by the tests -> excluded
        t3 = an.table3(rows, mutants_df(), checks_df(), top_k=5, per_class=2)
        self.assertEqual(list(t3.mutant_id), ["r-6", "r-7"])  # per-class cap of 2 keeps the smallest
        self.assertEqual(t3.iloc[0].stdin_bytes, 1)
        self.assertEqual(an.table3([], mutants_df(), checks_df()).shape[0], 0)

    def test_renderers_escape_properly(self):
        df = pd.DataFrame({"a_b": ["x|y", "50%"], "v": [1.23456, float("nan")]})
        md = an.df_to_markdown(df)
        self.assertIn("x\\|y", md)
        self.assertTrue(md.splitlines()[-1].rstrip().endswith("- |"))  # NaN renders as a dash
        self.assertIn("1.23", md)
        tex = an.df_to_latex(df, "Cap_tion & more", "tab:x")
        self.assertIn("a\\_b", tex)
        self.assertIn("50\\%", tex)
        self.assertIn("Cap\\_tion \\& more", tex)
        self.assertEqual(an.df_to_markdown(pd.DataFrame()), "_(no data)_\n")


class CostTests(unittest.TestCase):
    def test_cpu_usd_uses_the_larger_of_wall_and_cpu(self):
        self.assertAlmostEqual(cpu_usd(1000, 100, 100, COST), 1.0 * COST.cpu_core_usd_per_sec)
        self.assertAlmostEqual(cpu_usd(1000, 1500, 500, COST), 2.0 * COST.cpu_core_usd_per_sec)

    def test_amortised_llm_cost(self):
        rows = [telemetry_from_check(m, c, COST) for _, m, c in synthetic_checks() if c.verifier == "diff_fuzz" and c.budget_tier == "inputs:50"]
        ledger = LlmLedger()
        ledger.add("r", "fuzz_grammar", LlmResponse("", 1_000_000, 100_000))
        out = finalize_records(rows, ledger, COST)
        total = 0.8 + 0.4
        self.assertAlmostEqual(out[0].amortized_llm_usd, total / 10)
        self.assertAlmostEqual(out[0].amortized_llm_tokens, 1_100_000 / 10)
        self.assertAlmostEqual(out[0].total_check_usd, cpu_usd(10, 8, 1, COST) + total / 10)
        self.assertAlmostEqual(sum(r.amortized_llm_usd for r in out), total)  # nothing lost or double counted

    def test_tracker_writes_jsonl_and_finalizes(self):
        with tempfile.TemporaryDirectory() as d:
            tr = CostTracker(Path(d) / "run" / "t.jsonl", COST)
            for _, m, c in synthetic_checks()[:4]:
                tr.record(m, c)
            self.assertEqual(len(tr.load()), 4)
            ledger = LlmLedger()
            ledger.add("r", "fuzz_grammar", LlmResponse("", 10, 10))
            tr.finalize(ledger)
            recs = tr.load()
            self.assertEqual(len(recs), 4)
            self.assertTrue(any(r.amortized_llm_usd > 0 for r in recs if r.verifier_name == "diff_fuzz"))
            self.assertTrue(all(r.amortized_llm_usd == 0 for r in recs if r.verifier_name == "existing_tests"))


class OptimizerTests(unittest.TestCase):
    def test_formula(self):
        self.assertAlmostEqual(expected_cost_formula([1, 10, 100], [0.5, 0.5, 1.0]), 1 + 0.5 * 10 + 0.25 * 100)
        self.assertEqual(expected_cost_formula([], []), 0.0)

    def test_simulation_matches_formula_for_constant_costs(self):
        stages, n = build_stage_data(checks_df())
        by = {s.stage.label: s for s in stages}
        order = (by["existing_tests[suite]"], by["diff_fuzz[inputs:50]"], by["kani[unwind:16]"])
        union = np.zeros(n, bool)
        for s in stages:
            union |= s.caught
        ev = simulate_ladder(order, n, union)
        p = [s["conditional_catch_prob"] for s in ev.per_stage]
        costs = [float(np.mean(s.usd)) for s in order]
        # costs are constant per stage except kani (N/A rows cost the same here), so the closed form applies
        self.assertAlmostEqual(ev.expected_usd, expected_cost_formula(costs, p), places=12)
        self.assertAlmostEqual(ev.p_catch, 0.9)  # m8 is never caught
        self.assertAlmostEqual(ev.p_catch_detectable, 1.0)
        self.assertEqual([s["marginal_recall"] for s in ev.per_stage], [0.4, 0.4, 0.1])

    def test_ladders_have_one_stage_per_family_and_front_is_non_dominated(self):
        stages, n = build_stage_data(checks_df())
        ladders = list(enumerate_ladders(stages, 3))
        for lad in ladders:
            self.assertEqual(len({s.stage.verifier for s in lad}), len(lad))
        # 3 families (tests x1, fuzz x2 budgets, kani x1): 4 singles + 2 budgets*... = 4 + 2*(2+1+2) + 6*2 = 26
        self.assertEqual(len(ladders), 4 + 2 * (2 + 1 + 2) + 6 * 2)
        union = np.zeros(n, bool)
        for s in stages:
            union |= s.caught
        evals = [simulate_ladder(l, n, union) for l in ladders]
        front = pareto_front(evals)
        for f in front:
            for o in evals:
                self.assertFalse(o.expected_usd < f.expected_usd and o.p_catch_detectable > f.p_catch_detectable)
        costs = [f.expected_usd for f in front]
        recalls = [f.p_catch_detectable for f in front]
        self.assertEqual(costs, sorted(costs))
        self.assertEqual(recalls, sorted(recalls))  # more recall always costs more along the front

    def test_policy_and_target_recall(self):
        pol = optimize(checks_df(), LadderOptimizerConfig(target_recall=1.0, max_stages=3))
        rec = pol["recommended_ladder"]
        self.assertAlmostEqual(rec["p_catch_detectable"], 1.0)
        self.assertEqual(pol["n_detectable_mutants"], 9)
        self.assertIn("kani[unwind:16]", rec["stages"])  # needed to reach m9
        self.assertEqual(rec["stages_detail"][0]["order"], 1)
        # cheaper target: the fuzzer alone (cheap) gets 4/9 detectable; tests+fuzz get 8/9
        pol2 = optimize(checks_df(), LadderOptimizerConfig(target_recall=0.85, max_stages=3))
        self.assertNotIn("kani[unwind:16]", pol2["recommended_ladder"]["stages"])
        self.assertLess(pol2["recommended_ladder"]["expected_total_usd"], rec["expected_total_usd"])
        for st in pol2["recommended_ladder"]["stages_detail"]:
            if st["verifier"] == "diff_fuzz":
                self.assertEqual(st["max_inputs"], int(st["budget_tier"].split(":")[1]))

    def test_tests_first_constraint_and_json_validity(self):
        pol = optimize(checks_df(), LadderOptimizerConfig(target_recall=0.8, max_stages=2, tests_first=True))
        self.assertEqual(pol["recommended_ladder"]["stages"][0], "existing_tests[suite]")
        with tempfile.TemporaryDirectory() as d:
            p = write_policy(pol, Path(d) / "a" / "ladder_policy.json", run_id="R")
            text = p.read_text()
            json.loads(text, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))  # no NaN / Infinity
            self.assertEqual(json.loads(text)["source_run_id"], "R")

    def test_unreachable_target_falls_back_to_best_recall(self):
        pol = optimize(checks_df(), LadderOptimizerConfig(target_recall=1.0, max_stages=1))
        self.assertIn("unreachable", pol["selection_reason"])


if __name__ == "__main__":
    unittest.main()
