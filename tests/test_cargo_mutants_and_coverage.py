import json
import unittest
from pathlib import Path

from fault_injection import cargo_mutants_runner as cm
from fault_injection.coverage import is_covered, parse_llvm_cov_json, parse_show_env, parse_tarpaulin_json

SAMPLE = json.dumps([
    {"package": "lnum", "file": "src/main.rs", "function": {"function_name": "find_term", "return_type": "-> Option<usize>",
     "span": {"start": {"line": 18, "column": 1}, "end": {"line": 24, "column": 2}}},
     "span": {"start": {"line": 19, "column": 8}, "end": {"line": 19, "column": 10}},
     "replacement": "!=", "genre": "BinaryOperator", "name": "replace == with !=",
     "diff": "--- src/main.rs\n+++ src/main.rs\t replace == with !=\n@@ -19 +19 @@\n-    if nul {\n+    if !nul {\n"},
    {"package": "lnum", "file": "src/main.rs", "function": {"function_name": "checksum_update"},
     "span": {"start": {"line": 55, "column": 40}, "end": {"line": 57, "column": 2}},
     "replacement": "Default::default()", "genre": "FnValue", "name": "replace checksum_update -> u32 with Default::default()", "diff": "--- a\n+++ b\n"},
    {"package": "lnum", "file": "src/main.rs", "function": None, "span": {"start": {"line": 80, "column": 1}, "end": {"line": 80, "column": 5}},
     "replacement": "()", "genre": "MatchArm", "name": "delete match arm", "diff": None},
    {"package": "lnum", "file": "src/lib.rs", "span": {"start": {"line": 3, "column": 1}, "end": {"line": 3, "column": 2}},
     "replacement": "x", "genre": "StructField", "name": "other", "diff": "d"},
])


class CargoMutantsTests(unittest.TestCase):
    def test_parse_and_classify(self):
        ms = cm.parse_mutants_json(SAMPLE)
        self.assertEqual([m.category for m in ms], [
            "cargo_mutants_operator", "cargo_mutants_return_value", "cargo_mutants_match_arm", "cargo_mutants_other"])
        self.assertEqual((ms[0].file, ms[0].line, ms[0].function), ("src/main.rs", 19, "find_term"))
        self.assertIsNone(ms[2].function)

    def test_invalid_json(self):
        for bad in ("not json", '{"a": 1}'):
            with self.assertRaises(cm.CargoMutantsError):
                cm.parse_mutants_json(bad)

    def test_records_skip_mutants_without_diff(self):
        ms = cm.parse_mutants_json(SAMPLE)
        recs = [cm.to_record("lnum", m) for m in ms]
        self.assertEqual([r is None for r in recs], [False, False, True, False])
        self.assertTrue(recs[0].mutant_id.startswith("lnum-cm-"))
        self.assertEqual(recs[0].rule_id, "cargo-mutants:BinaryOperator")
        self.assertTrue(recs[0].patch_diff.endswith("\n"))

    def test_stratified_sample_is_balanced_and_deterministic(self):
        items = [cm.CargoMutant(f"m{i}", "f.rs", i, i, 1, g, None, "", "d")
                 for i, g in enumerate(["BinaryOperator"] * 20 + ["FnValue"] * 20 + ["MatchArm"] * 2)]
        a = cm.stratified_sample(items, 9, 42, "r")
        b = cm.stratified_sample(items, 9, 42, "r")
        self.assertEqual([m.name for m in a], [m.name for m in b])
        cats = [m.category for m in a]
        self.assertEqual(cats.count("cargo_mutants_match_arm"), 2)  # small stratum fully used
        big = [cats.count("cargo_mutants_operator"), cats.count("cargo_mutants_return_value")]
        self.assertEqual(sum(big), 7)
        self.assertLessEqual(abs(big[0] - big[1]), 1)  # the rest is shared evenly
        self.assertEqual(len(cm.stratified_sample(items, 1000, 1, "r")), 42)
        self.assertNotEqual([m.name for m in a], [m.name for m in cm.stratified_sample(items, 9, 7, "r")])


class CoverageTests(unittest.TestCase):
    def test_tarpaulin(self):
        text = json.dumps({"files": [{"path": ["/w", "crate", "src", "main.rs"], "traces": [
            {"line": 10, "stats": {"Line": 3}}, {"line": 11, "stats": {"Line": 0}}, {"line": 12, "stats": {"Line": 1}}]}]})
        cov = parse_tarpaulin_json(text, Path("/w/crate"))
        self.assertEqual(cov, {"src/main.rs": {10, 12}})
        self.assertEqual(parse_tarpaulin_json(text), {"src/main.rs": {10, 12}})  # falls back to the 'src' suffix

    def test_llvm_cov_segments(self):
        text = json.dumps({"data": [{"files": [{"filename": "/w/crate/src/main.rs", "segments": [
            [5, 1, 4, True, True, False], [8, 1, 0, True, True, False], [10, 1, 2, True, True, False], [12, 2, 0, False, False, False]]}]}]})
        cov = parse_llvm_cov_json(text, Path("/w/crate"))
        self.assertEqual(cov["src/main.rs"], {5, 6, 7, 10, 11})

    def test_show_env(self):
        env = parse_show_env("export RUSTFLAGS='-C instrument-coverage'\nexport LLVM_PROFILE_FILE=\"/t/x-%m.profraw\"\n# c\nCARGO_X=1\n")
        self.assertEqual(env, {"RUSTFLAGS": "-C instrument-coverage", "LLVM_PROFILE_FILE": "/t/x-%m.profraw", "CARGO_X": "1"})

    def test_is_covered(self):
        cov = {"src/a.rs": {5, 9}}
        self.assertTrue(is_covered(cov, "src/a.rs", 5, None))
        self.assertTrue(is_covered(cov, "src/a.rs", 6, 9))  # any line of the span
        self.assertFalse(is_covered(cov, "src/a.rs", 6, 8))
        self.assertFalse(is_covered(cov, "src/missing.rs", 5, 5))


if __name__ == "__main__":
    unittest.main()
