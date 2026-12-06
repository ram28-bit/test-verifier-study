import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actor_harness.config import Tier3Config
from actor_harness.llm import LlmError, LlmLedger, LlmResponse, PromptTemplate, extract_fenced, usage_cost_usd
from tests.helpers import EXAMPLE_CRATE, ROOT
from verifiers import symbolic_kani as sk

SUCCESS = "Checking harness verify_x...\nVERIFICATION:- SUCCESSFUL\nVerification Time: 0.1s\n"
FAILURE = ('Check 3: x.assertion.1\n\t - Status: FAILURE\n\t - Description: "equivalence violated"\n\nVERIFICATION:- FAILED\n')
UNWIND = ('Check 1: f.unwind.0\n\t - Status: FAILURE\n\t - Description: "unwinding assertion loop 0"\n\nVERIFICATION:- FAILED\n')
MIXED = UNWIND.replace("VERIFICATION:- FAILED", "") + FAILURE


class KaniTests(unittest.TestCase):
    def test_output_parsing(self):
        self.assertEqual(sk.parse_kani_output(SUCCESS), "SUCCESS")
        self.assertEqual(sk.parse_kani_output(FAILURE), "FAILURE")
        self.assertEqual(sk.parse_kani_output(UNWIND), "UNWIND")  # insufficient bound is NOT a counterexample
        self.assertEqual(sk.parse_kani_output(MIXED), "FAILURE")  # a real failure alongside it still counts
        self.assertEqual(sk.parse_kani_output("error: no such command"), "UNKNOWN")

    def test_harness_coverage_and_loading(self):
        h = sk.KaniHarness("u", "src/main.rs", "code", ["find_term"])
        self.assertTrue(h.covers("src/main.rs", "find_term"))
        self.assertFalse(h.covers("src/main.rs", "other"))
        self.assertFalse(h.covers("src/lib.rs", "find_term"))
        self.assertTrue(sk.KaniHarness("u", "src/main.rs", "c").covers("src/main.rs", None))
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(sk.load_harness(Path(d), "u"))
            (Path(d) / "u").mkdir()
            (Path(d) / "u" / "harness.json").write_text(h.to_json())
            back = sk.load_harness(Path(d), "u")
            self.assertEqual((back.target_file, back.target_functions, back.code), ("src/main.rs", ["find_term"], "code"))

    def test_tier3_is_not_applicable_when_it_cannot_judge(self):
        from actor_harness.workspace import Workspace

        cfg = Tier3Config()
        with Workspace(EXAMPLE_CRATE) as ws:
            h = sk.KaniHarness("u", "src/main.rs", "code", ["find_term"])
            r = sk.run_tier3(ws, None, "src/main.rs", "find_term", cfg)
            self.assertEqual((r.caught, r.status), (None, "UNSUPPORTED"))
            r = sk.run_tier3(ws, h, "src/main.rs", "elsewhere", cfg)
            self.assertIsNone(r.caught)
            bad = sk.KaniHarness("u", "src/main.rs", "code", baseline_validated=False)
            self.assertEqual(sk.run_tier3(ws, bad, "src/main.rs", None, cfg).details["kani_status"], "INVALID_HARNESS")
            with mock.patch.object(sk, "kani_available", return_value=False):
                r = sk.run_tier3(ws, h, "src/main.rs", "find_term", cfg)
            self.assertIsNone(r.caught)
            self.assertIn("not installed", r.details["kani_status"])

    def test_tier3_caught_only_on_real_failure(self):
        from actor_harness.proc import ProcResult
        from actor_harness.workspace import Workspace

        h = sk.KaniHarness("u", "src/main.rs", "#[cfg(kani)] mod v {}", ["find_term"])
        res = lambda: ProcResult(1, b"", b"", False, 12.0, 10.0, 1.0, 50.0)
        with Workspace(EXAMPLE_CRATE) as ws, mock.patch.object(sk, "kani_available", return_value=True):
            for status, caught in (("FAILURE", True), ("SUCCESS", False), ("UNWIND", False), ("TIMEOUT", False)):
                with mock.patch.object(sk, "run_kani", return_value=(status, res())):
                    r = sk.run_tier3(ws, h, "src/main.rs", "find_term", Tier3Config(unwind_bound=8))
                self.assertEqual((r.caught, r.budget_tier), (caught, "unwind:8"), status)
                self.assertEqual(r.wall_clock_ms, 12.0)

    def test_harness_is_appended_once_with_marker(self):
        from actor_harness.workspace import Workspace

        h = sk.KaniHarness("u", "src/main.rs", "#[cfg(kani)]\nmod verification {}", [])
        with Workspace(EXAMPLE_CRATE) as ws:
            sk._append_harness(ws, h)
            sk._append_harness(ws, h)
            self.assertEqual((ws.root / "src" / "main.rs").read_text().count(sk.HARNESS_MARKER), 1)


class PromptTests(unittest.TestCase):
    def test_shipped_prompts_parse_and_expose_their_placeholders(self):
        expect = {
            "c2rust_semantic_fault_injection.txt": {"fault_category", "reference_c_source", "target_rust_function"},
            "cli_differential_fuzz_grammar_gen.txt": {"utility_name", "cli_help_output", "c_main_source"},
            "kani_symbolic_harness_gen.txt": {"unwind_bound", "reference_c_source", "candidate_rust_function"},
        }
        for name, fields in expect.items():
            t = PromptTemplate.load(ROOT / "prompts" / name)
            self.assertEqual(t.fields(), fields, name)
            self.assertTrue(t.system.strip() and t.user.strip(), name)

    def test_render_is_single_pass_and_brace_safe(self):
        t = PromptTemplate.load(ROOT / "prompts" / "cli_differential_fuzz_grammar_gen.txt")
        system, user = t.render(utility_name="u", cli_help_output="{utility_name} {x}", c_main_source="int main(){return 0;}")
        self.assertIn("{utility_name} {x}", user)  # substituted values are not re-expanded
        self.assertIn("int main(){return 0;}", user)
        self.assertNotIn("{cli_help_output}", user)

    def test_missing_field_and_bad_template(self):
        with self.assertRaises(LlmError):
            PromptTemplate.parse("[SYSTEM]\nx {a}\n[USER]\ny").render()
        with self.assertRaises(LlmError):
            PromptTemplate.parse("no sections")

    def test_extract_fenced_and_cost_and_ledger(self):
        text = "a\n```json\n[1]\n```\nb\n```rust\nfn x() {}\n```\n"
        self.assertEqual(extract_fenced(text, "rust"), "fn x() {}\n")
        self.assertEqual(extract_fenced(text, "JSON"), "[1]\n")
        with self.assertRaises(LlmError):
            extract_fenced(text, "python")
        self.assertAlmostEqual(usage_cost_usd(1_000_000, 500_000, 0.8, 4.0), 0.8 + 2.0)
        ledger = LlmLedger()
        ledger.add("u", "fuzz_grammar", LlmResponse("x", 100, 40))
        ledger.add("u", "fuzz_grammar", LlmResponse("x", 1, 2))
        ledger.add("v", "kani_harness", LlmResponse("x", 7, 8))
        self.assertEqual(ledger.totals("u", "fuzz_grammar"), (101, 42))
        self.assertEqual(LlmLedger.from_json(ledger.to_json()).totals("v", "kani_harness"), (7, 8))
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sub" / "l.json"
            ledger.save(p)
            self.assertEqual(LlmLedger.load(p).totals("u", "fuzz_grammar"), (101, 42))
            self.assertEqual(LlmLedger.load(Path(d) / "none.json").records, [])

    def test_prompt_files_contain_no_control_characters(self):
        for path in list((ROOT / "prompts").rglob("*.txt")) + list((ROOT / "prompts").rglob("*.md")):
            text = path.read_text(encoding="utf-8")
            bad = [c for c in text if ord(c) < 32 and c not in "\n\t\r" or 0x7F <= ord(c) <= 0x9F]
            self.assertEqual(bad, [], path.name)


if __name__ == "__main__":
    unittest.main()
