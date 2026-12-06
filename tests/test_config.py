import tempfile
import unittest
from pathlib import Path

from actor_harness.config import ConfigError, config_from_dict, load_config
from tests.helpers import CONFIG_PATH


class ConfigTests(unittest.TestCase):
    def test_shipped_config_loads_with_original_values(self):
        cfg = load_config(CONFIG_PATH)
        self.assertEqual(cfg.benchmark.name, "actor_cli_63")
        self.assertTrue(cfg.benchmark.require_byte_identical_stdout)
        self.assertFalse(cfg.benchmark.require_byte_identical_stderr)
        self.assertEqual(cfg.benchmark.cli_timeout_sec, 5.0)
        self.assertEqual(cfg.fault_injection.seed, 42)
        self.assertEqual(cfg.fault_injection.max_cargo_mutants_per_repo, 30)
        self.assertEqual(cfg.fault_injection.semantic_mutants_per_category, 5)
        self.assertEqual(len(cfg.fault_injection.semantic_categories), 5)
        t2 = cfg.verifiers.tier2_diff_fuzz
        self.assertEqual(t2.input_budgets, [50, 250, 1000, 5000])
        self.assertEqual(t2.byte_mutation_rate, 0.35)
        self.assertEqual(cfg.verifiers.tier3_symbolic_kani.unwind_bound, 16)
        self.assertAlmostEqual(cfg.cost_model.cpu_core_usd_per_sec, 0.0000111)
        self.assertEqual(cfg.cost_model.llm_seed_gen_model, "claude-haiku-4-5")
        self.assertEqual(cfg.root, CONFIG_PATH.parent.parent)

    def test_mini_bench_config_loads(self):
        cfg = load_config(CONFIG_PATH.parent / "mini_bench_config.yaml")
        self.assertEqual(cfg.benchmark.data_dir, "examples/mini_bench")
        self.assertFalse(cfg.verifiers.tier3_symbolic_kani.enabled)
        self.assertEqual(cfg.fault_injection.max_cargo_mutants_per_repo, 0)

    def test_unknown_key_is_rejected_with_path(self):
        with self.assertRaises(ConfigError) as ctx:
            config_from_dict({"verifiers": {"tier2_diff_fuzz": {"input_budget": [1]}}})
        self.assertIn("verifiers.tier2_diff_fuzz", str(ctx.exception))
        self.assertIn("input_budget", str(ctx.exception))

    def test_type_errors(self):
        for bad in (
            {"benchmark": {"cli_timeout_sec": "fast"}},
            {"benchmark": {"require_exit_code_match": 1}},
            {"fault_injection": {"seed": 1.5}},
            {"verifiers": {"tier2_diff_fuzz": {"input_budgets": 50}}},
        ):
            with self.assertRaises(ConfigError, msg=str(bad)):
                config_from_dict(bad)

    def test_range_validation(self):
        for bad in (
            {"benchmark": {"cli_timeout_sec": 0}},
            {"verifiers": {"tier2_diff_fuzz": {"inject_nul_byte_prob": 1.5}}},
            {"verifiers": {"tier2_diff_fuzz": {"input_budgets": [100, 50]}}},
            {"verifiers": {"tier2_diff_fuzz": {"input_budgets": []}}},
            {"fault_injection": {"semantic_categories": ["not_a_category"]}},
            {"ladder_optimizer": {"target_recall": 0}},
        ):
            with self.assertRaises(ConfigError, msg=str(bad)):
                config_from_dict(bad)

    def test_defaults_and_int_to_float(self):
        cfg = config_from_dict({"benchmark": {"cli_timeout_sec": 3}})
        self.assertEqual(cfg.benchmark.cli_timeout_sec, 3.0)
        self.assertIsInstance(cfg.benchmark.cli_timeout_sec, float)
        self.assertEqual(cfg.verifiers.tier1_existing_tests.timeout_sec, 30.0)

    def test_resolve_paths(self):
        cfg = config_from_dict({}, root=Path("/proj"))
        self.assertEqual(cfg.resolve("data/x"), Path("/proj/data/x"))
        self.assertEqual(cfg.resolve("/abs/y"), Path("/abs/y"))

    def test_invalid_yaml_and_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "bad.yaml"
            p.write_text("benchmark: [unclosed", encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(p)
            with self.assertRaises(ConfigError):
                load_config(Path(d) / "missing.yaml")


if __name__ == "__main__":
    unittest.main()
