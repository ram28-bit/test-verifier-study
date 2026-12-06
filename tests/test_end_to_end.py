"""Full pipeline on a stand-in 'crate' (a Python script), with only cargo stubbed.

evaluate -> analyze -> optimize, with real process execution, real patch application,
real differential fuzzing, real cost telemetry. This validates the plumbing of every
stage without needing a Rust toolchain.
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actor_harness.cli_runner import Executor, OracleConfig
from actor_harness.config import config_from_dict
from actor_harness.filter_corpus import BaselineEntry, BaselineManifest, save_manifest
from actor_harness.models import CliInvocation
from actor_harness.proc import ProcResult
from analysis.analyze_study import analyze_run, load_run
from analysis.ladder_optimizer import optimize, write_policy
from fault_injection.models import MutantRecord, make_mutant_id, unified_diff, write_records
from verifiers import existing_tests, run_ladder_eval

PROGRAM = f"""#!{sys.executable}
import sys
def read(path):
    if path == "-":
        return sys.stdin.buffer.read()
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None
def main():
    status = 0
    out = sys.stdout.buffer
    for p in sys.argv[1:] or ["-"]:
        data = read(p)
        if data is None:
            sys.stderr.write("cannot open\\n")
            status = 1
            continue
        n = 0
        for line in data.split(b"\\n"):
            n += 1
            out.write(b"%6d\\t" % n + line + b"\\n")
    out.flush()
    sys.exit(status)
main()
"""

MUTATIONS = {
    "utf8": ('out.write(b"%6d\\t" % n + line + b"\\n")', 'out.write(b"%6d\\t" % n + line.decode("utf-8", "replace").encode() + b"\\n")', "utf8_lossy_coercion"),
    "exit": ("status = 1\n", "status = 0\n", "exit_code_or_error_swallowing"),
    "format": ('b"%6d\\t"', 'b"%5d\\t"', "integer_overflow_or_sign_cast"),
    "equiv": ("        n = 0\n", "        n = 0  # unchanged behaviour\n", "state_or_flag_reset_omission"),
}


def fake_cargo_build(crate_dir, target_dir, *, extra_args=(), timeout=0, prefer_bin=None):
    out = Path(target_dir) / "release" / "util"
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(Path(crate_dir) / "src" / "main.rs", out)
    out.chmod(0o755)
    return out, ProcResult(0, b"", b"", False, 5.0, 4.0, 1.0, 20.0)


def fake_cargo_test(crate_dir, target_dir, extra_args, timeout):
    return ProcResult(0, b"ok", b"", False, 50.0, 40.0, 5.0, 30.0)


class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        crate = root / "data" / "actor_bench" / "util" / "rust_crate"
        (crate / "src").mkdir(parents=True)
        (crate / "src" / "main.rs").write_text(PROGRAM)
        (root / "data" / "actor_bench" / "util" / "c_src").mkdir()
        tests = root / "data" / "actor_bench" / "util" / "tests"
        tests.mkdir()
        ref = root / "build" / "util" / "bin_c"
        ref.parent.mkdir(parents=True)
        shutil.copy2(crate / "src" / "main.rs", ref)
        ref.chmod(0o755)

        # The project's own tests: ASCII-only, happy path only (no missing file, no raw bytes).
        with Executor(OracleConfig()) as ex:
            for name, inv in {
                "basic": CliInvocation.make(["a.txt"], files={"a.txt": b"alpha\nbeta\n"}),
                "stdin": CliInvocation.make([], b"one\ntwo\n"),
            }.items():
                r = ex.execute(ref, inv)
                d = inv.to_dict()
                d.update(name=name, expected_stdout_hex=r.stdout.hex(), expected_exit_code=r.returncode)
                (tests / f"{name}.json").write_text(json.dumps(d))

        entry = BaselineEntry("util", str(root / "data/actor_bench/util/c_src"), str(crate), str(tests), str(ref), str(ref), 2, "passed")
        save_manifest(BaselineManifest("e2e", [entry]), root / "data" / "verified_baseline_manifest.json")

        old = (crate / "src" / "main.rs").read_text()
        records = []
        for key, (a, b, cat) in MUTATIONS.items():
            assert a in old, key
            patch = unified_diff("src/main.rs", old, old.replace(a, b, 1))
            records.append(MutantRecord(make_mutant_id("util", "semantic_injector", patch), "util", "semantic_injector", cat,
                                        "src/main.rs", 1, patch, description=key, function="main", compiles=True))
        write_records(records, root / "data" / "mutants", "util")
        cls.ids = {r.description: r.mutant_id for r in records}

        cls.cfg = config_from_dict({
            "verifiers": {"tier2_diff_fuzz": {"input_budgets": [20, 60], "time_budgets_sec": [0.5, 30.0], "max_wall_clock_sec": 30.0},
                          "tier1_existing_tests": {"timeout_sec": 10.0}},
        }, root=root)
        with mock.patch.object(run_ladder_eval, "cargo_build", fake_cargo_build), \
             mock.patch.object(existing_tests, "run_cargo_test", fake_cargo_test):
            cls.run_dir = run_ladder_eval.run_study(cls.cfg, "E2E")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def rows(self):
        text = (self.run_dir / "mutant_results.jsonl").read_text()
        return {json.loads(l)["mutant"]["description"]: json.loads(l) for l in text.splitlines()}

    def checks(self, key):
        return {c["budget_tier"]: c for c in self.rows()[key]["checks"]}

    def test_run_artifacts_exist(self):
        for name in ("mutant_results.jsonl", "verification_telemetry.jsonl", "llm_ledger.json", "run_meta.json"):
            self.assertTrue((self.run_dir / name).exists(), name)
        meta = json.loads((self.run_dir / "run_meta.json").read_text())
        self.assertEqual(meta["run_id"], "E2E")
        self.assertIn("python", meta["tool_versions"])

    def test_tier1_only_catches_the_visible_format_fault(self):
        caught = {k: self.checks(k)["suite"]["caught"] for k in MUTATIONS}
        self.assertEqual(caught, {"utf8": False, "exit": False, "format": True, "equiv": False})
        self.assertEqual(self.checks("format")["suite"]["status"], "caught_cli_case")

    def test_fuzzer_catches_the_faults_tests_missed(self):
        for key, expect in {"utf8": True, "exit": True, "format": True, "equiv": False}.items():
            self.assertEqual(self.checks(key)["inputs:60"]["caught"], expect, key)
        for key in ("utf8", "exit"):
            self.assertIsNotNone(self.checks(key)["inputs:60"]["inputs_to_catch"])
        self.assertIsNone(self.checks("equiv")["inputs:60"]["inputs_to_catch"])
        self.assertEqual(self.checks("equiv")["inputs:60"]["inputs_executed"], 60)

    def test_counterexamples_are_minimized_and_explained(self):
        ce = self.rows()["utf8"]["counterexample"]
        self.assertEqual(ce["divergence"]["kind"], "stdout")
        self.assertLessEqual(ce["minimized_size_bytes"], ce["original_size_bytes"])
        self.assertTrue(any(b >= 0x80 for b in bytes.fromhex(ce["invocation"]["stdin_hex"])))
        ce2 = self.rows()["exit"]["counterexample"]
        self.assertEqual(ce2["divergence"]["kind"], "exit_code")
        self.assertEqual((ce2["divergence"]["c_exit"], ce2["divergence"]["rust_exit"]), (1, 0))
        self.assertIsNone(self.rows()["equiv"]["counterexample"])

    def test_kani_is_not_applicable_without_a_harness(self):
        k = self.checks("utf8")["unwind:16"]
        self.assertIsNone(k["caught"])
        self.assertEqual(k["status"], "UNSUPPORTED")

    def test_telemetry_is_complete_and_costed(self):
        lines = [json.loads(l) for l in (self.run_dir / "verification_telemetry.jsonl").read_text().splitlines()]
        self.assertEqual(len(lines), 4 * (1 + 4 + 1))  # tests + 4 fuzz checkpoints + kani, per mutant
        for r in lines:
            self.assertGreaterEqual(r["total_check_usd"], 0.0)
        fuzz = [r for r in lines if r["verifier_name"] == "diff_fuzz" and r["budget_tier"] == "inputs:60"]
        self.assertTrue(all(r["total_check_usd"] > 0 and r["wall_clock_ms"] > 0 for r in fuzz))

    def test_analysis_numbers(self):
        summary = analyze_run(self.run_dir)
        h = summary["headline"]
        self.assertEqual((h["injected_faults"], h["silent_escapes"]), (4, 3))
        self.assertAlmostEqual(h["test_lying_rate_pct"], 75.0)
        self.assertEqual((h["confirmed_escapes"], h["undetected_by_any_check"]), (2, 1))
        report = self.run_dir / "report"
        for stem in ("table1_how_often_tests_lie", "table2_detection_vs_cost", "table3_case_studies"):
            for ext in ("csv", "md", "tex"):
                self.assertTrue((report / f"{stem}.{ext}").stat().st_size > 0, stem + ext)
        for fig in ("fig_lying_rate_by_category", "fig_detection_vs_cost"):
            self.assertTrue((report / f"{fig}.png").stat().st_size > 1000)
            self.assertTrue((report / f"{fig}.pdf").exists())
        t3 = (report / "table3_case_studies.csv").read_text()
        self.assertIn("utf8", t3)
        self.assertIn("exit", t3)
        self.assertNotIn("format", t3)  # the visible fault was caught by tests: not a case study
        json.loads((report / "summary.json").read_text())

    def test_ladder_policy(self):
        _, checks, _ = load_run(self.run_dir)
        pol = optimize(checks, self.cfg.ladder_optimizer)
        self.assertEqual(pol["n_mutants"], 4)
        self.assertEqual(pol["n_detectable_mutants"], 3)
        rec = pol["recommended_ladder"]
        self.assertAlmostEqual(rec["p_catch_detectable"], 1.0)
        self.assertTrue(any(s.startswith("diff_fuzz") for s in rec["stages"]))
        path = write_policy(pol, self.cfg.resolve("artifacts/ladder_policy.json"), "E2E")
        self.assertEqual(json.loads(path.read_text())["schema_version"], "1.0")

    def test_cli_analyze_and_optimize_commands(self):
        import contextlib
        import io

        import yaml

        from actor_harness.cli import main

        cfg_dir = self.cfg.root / "configs"
        cfg_dir.mkdir(exist_ok=True)
        (cfg_dir / "exp.yaml").write_text(yaml.safe_dump({"verifiers": {"tier2_diff_fuzz": {"input_budgets": [20, 60], "time_budgets_sec": [0.5, 30.0]}}}))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(main(["--config", str(cfg_dir / "exp.yaml"), "analyze", "--run-id", "E2E"]), 0)
            self.assertEqual(main(["--config", str(cfg_dir / "exp.yaml"), "optimize", "--run-id", "E2E", "--output", str(self.cfg.root / "p.json")]), 0)
        out = buf.getvalue()
        self.assertIn("ALL FAULTS", out)
        self.assertIn("recommended ladder:", out)
        self.assertTrue((self.cfg.root / "p.json").exists())

    def test_resume_skips_finished_mutants(self):
        before = (self.run_dir / "mutant_results.jsonl").read_text()
        with mock.patch.object(run_ladder_eval, "cargo_build", side_effect=AssertionError("must not rebuild")):
            run_ladder_eval.run_study(self.cfg, "E2E")
        self.assertEqual((self.run_dir / "mutant_results.jsonl").read_text(), before)
        self.assertEqual(len((self.run_dir / "verification_telemetry.jsonl").read_text().splitlines()), 24)

    def test_build_failures_are_recorded_not_fatal(self):
        from actor_harness.dataset import BuildError

        with mock.patch.object(run_ladder_eval, "cargo_build", side_effect=BuildError("nope")), \
             mock.patch.object(existing_tests, "run_cargo_test", fake_cargo_test):
            run_ladder_eval.run_study(self.cfg, "E2E_BROKEN", max_mutants_per_repo=2)
        rows = [json.loads(l) for l in (self.cfg.resolve("runs/E2E_BROKEN") / "mutant_results.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(not r["build_ok"] and "build_failed" in r["error"] for r in rows))


if __name__ == "__main__":
    unittest.main()
