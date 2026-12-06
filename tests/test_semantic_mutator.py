import tempfile
import unittest
from pathlib import Path

from actor_harness.config import SEMANTIC_CATEGORIES
from actor_harness.llm import LlmResponse, PromptTemplate
from actor_harness.workspace import Workspace
from fault_injection.semantic_mutator import (
    SemanticMutator,
    apply_candidate,
    c_function_source,
    find_candidates,
)
from tests.helpers import EXAMPLE_C_SRC, EXAMPLE_CRATE, ROOT


def mutate(src: str, rule: str) -> list[str]:
    return [apply_candidate(src, c) for c in find_candidates(src) if c.rule_id == rule]


class RuleTests(unittest.TestCase):
    def test_utf8_write_all_lossy(self):
        (out,) = mutate("fn f(o: &mut impl Write, buf: &[u8]) { o.write_all(buf).unwrap(); }", "utf8.write_all_lossy")
        self.assertIn("o.write_all(String::from_utf8_lossy(buf).as_bytes())", out)

    def test_utf8_skips_literal_writes_and_comments(self):
        src = 'fn f(o: &mut W) { o.write_all(b"\\n").unwrap(); /* o.write_all(x) */ // o.write_all(y)\n }'
        self.assertEqual(mutate(src, "utf8.write_all_lossy"), [])

    def test_utf8_fs_read_and_read_to_end(self):
        (a,) = mutate("fn f(p: &Path) { let d = std::fs::read(p).unwrap(); }", "utf8.fs_read_via_string")
        self.assertIn("std::fs::read_to_string(p).map(|__tlv_s| __tlv_s.into_bytes())", a)
        self.assertEqual(mutate("fn f(p: &Path) { fs::read_to_string(p); fs::read_dir(p); }", "utf8.fs_read_via_string"), [])
        (b,) = mutate("fn f() { io::stdin().lock().read_to_end(&mut buf).ok(); }", "utf8.read_to_end_via_string")
        self.assertIn("io::stdin().lock().read_to_string(&mut __tlv_s)", b)
        self.assertIn("buf.extend_from_slice(__tlv_s.as_bytes())", b)

    def test_integer_rules(self):
        outs = mutate("fn f(a: u32, b: u32) -> u32 { a.wrapping_add(b).wrapping_mul(3) }", "int.wrapping_to_saturating")
        self.assertEqual(len(outs), 2)
        self.assertTrue(any("saturating_add" in o for o in outs))
        casts = mutate("fn f(x: i64) -> u32 { x as u32 }", "int.cast_signedness_flip")
        self.assertEqual(casts, ["fn f(x: i64) -> u32 { x as i32 }"])
        masks = mutate("fn f(x: u32) -> u32 { (x & 0xFF) | (x & 0xffffffff) }", "int.mask_narrowing")
        self.assertEqual(len(masks), 2)
        self.assertTrue(any("0x7F)" in m for m in masks))
        self.assertTrue(any("0x7fffffff" in m for m in masks))

    def test_nul_and_slice_rules(self):
        (a,) = mutate("fn f(b: &[u8], n: usize) -> &[u8] { &b[..n] }", "nul.slice_end_minus_one")
        self.assertIn("&b[..n.saturating_sub(1)]", a)
        (c,) = mutate("fn f(b: &[u8]) -> &[u8] { &b[2..=b.len()] }", "nul.slice_end_minus_one")
        self.assertIn("&b[2..b.len()]", c)
        (p,) = mutate("fn f(b: &[u8]) -> Option<usize> { b.iter().position(|&x| x == 0) }", "nul.position_off_by_one")
        self.assertIn("position(|&x| x == 0).map(|__tlv_p| __tlv_p + 1)", p)
        self.assertEqual(mutate("fn f(b: &[u8]) -> Option<usize> { b.iter().position(|&x| x == b'a') }", "nul.position_off_by_one"), [])
        (t,) = mutate("fn f() {\n    out.push(0);\n    out.push(1);\n}\n", "nul.terminator_push_dropped")
        self.assertEqual(t, "fn f() {\n    out.push(1);\n}\n")

    def test_exit_and_error_rules(self):
        outs = mutate("fn f() { if bad { std::process::exit(2); } process::exit(0); exit(code); }", "exit.nonzero_to_zero")
        self.assertEqual(len(outs), 2)  # exit(0) is already success
        self.assertTrue(any("exit(0); } process::exit(0)" in o for o in outs))
        self.assertEqual(mutate("fn exit(c: i32) {}", "exit.nonzero_to_zero"), [])
        self.assertEqual(len(mutate("fn f() -> ExitCode { ExitCode::from(3); ExitCode::FAILURE }", "exit.failure_to_success")), 1)
        src = 'fn f() { a.unwrap(); b.expect("msg"); c.unwrap_or(1); }'
        unwrap = mutate(src, "err.unwrap_to_default") + mutate(src, "err.expect_to_default")
        self.assertEqual(len(unwrap), 2)  # unwrap_or(1) is untouched
        self.assertTrue(all("unwrap_or_default()" in u for u in unwrap))

    def test_state_reset_only_in_loops_and_for_outer_variables(self):
        src = """fn f(files: &[&str]) {
    let mut n = 0;
    let mut buf = Vec::new();
    n = 0;
    for _ in files {
        let mut local = 0;
        local = 0;
        n += 1;
        n = 0;
        buf.clear();
    }
}
"""
        outs = mutate(src, "state.reset_omitted")
        self.assertEqual(len(outs), 2)  # `n = 0;` and `buf.clear();` inside the loop only
        self.assertTrue(all("local = 0;" in o for o in outs))
        self.assertTrue(any("        n = 0;\n" not in o and "buf.clear()" in o for o in outs))

    def test_test_code_and_comments_are_never_mutated(self):
        src = """fn main() { run(); }
// std::process::exit(1);
#[cfg(test)]
mod tests {
    #[test]
    fn t() { std::process::exit(1); x.unwrap(); }
}
"""
        self.assertEqual(find_candidates(src), [])


class CrateGenerationTests(unittest.TestCase):
    def test_example_crate_covers_all_five_categories(self):
        recs = SemanticMutator(seed=42, per_category=5).generate(EXAMPLE_CRATE, "lnum")
        self.assertEqual({r.fault_category for r in recs}, set(SEMANTIC_CATEGORIES))
        for r in recs:
            self.assertEqual(r.source, "semantic_injector")
            self.assertTrue(r.patch_diff.startswith("--- a/src/main.rs"))
            self.assertGreater(r.line_number, 0)
            self.assertTrue(r.mutant_id.startswith("lnum-sem-"))
        self.assertEqual(len({r.mutant_id for r in recs}), len(recs))

    def test_determinism_and_seed_sensitivity(self):
        a = SemanticMutator(seed=1, per_category=2).generate(EXAMPLE_CRATE, "lnum")
        b = SemanticMutator(seed=1, per_category=2).generate(EXAMPLE_CRATE, "lnum")
        c = SemanticMutator(seed=2, per_category=2).generate(EXAMPLE_CRATE, "lnum")
        self.assertEqual([r.mutant_id for r in a], [r.mutant_id for r in b])
        self.assertNotEqual([r.mutant_id for r in a], [r.mutant_id for r in c])

    def test_quota_per_category(self):
        recs = SemanticMutator(seed=0, per_category=1).generate(EXAMPLE_CRATE, "lnum")
        counts = {}
        for r in recs:
            counts[r.fault_category] = counts.get(r.fault_category, 0) + 1
        self.assertTrue(all(v == 1 for v in counts.values()))

    def test_every_patch_applies_and_changes_exactly_the_target(self):
        recs = SemanticMutator(seed=3, per_category=10).generate(EXAMPLE_CRATE, "lnum")
        original = (EXAMPLE_CRATE / "src" / "main.rs").read_text()
        with Workspace(EXAMPLE_CRATE) as ws:
            for r in recs:
                ws.apply(r.patch_diff)
                changed = (ws.root / "src" / "main.rs").read_text()
                self.assertNotEqual(changed, original, r.rule_id)
                ws.revert()
                self.assertEqual((ws.root / "src" / "main.rs").read_text(), original)

    def test_category_filter(self):
        recs = SemanticMutator(per_category=3, categories=["exit_code_or_error_swallowing"]).generate(EXAMPLE_CRATE, "lnum")
        self.assertEqual({r.fault_category for r in recs}, {"exit_code_or_error_swallowing"})


class LlmPathTests(unittest.TestCase):
    class FakeLlm:
        def __init__(self, reply):
            self.reply, self.calls = reply, []

        def complete(self, system, user, *, max_tokens=4000):
            self.calls.append((system, user))
            return LlmResponse(self.reply, 100, 50)

    def test_llm_injection_builds_patch_from_fenced_function(self):
        src = "fn keep() {}\n\nfn target(x: u32) -> u32 {\n    x.wrapping_add(1)\n}\n"
        reply = "Here you go:\n```rust\nfn target(x: u32) -> u32 {\n    x.saturating_add(1)\n}\n```\n"
        with tempfile.TemporaryDirectory() as d:
            template = PromptTemplate.load(ROOT / "prompts" / "c2rust_semantic_fault_injection.txt")
            from actor_harness.llm import LlmLedger

            ledger, llm = LlmLedger(), self.FakeLlm(reply)
            m = SemanticMutator(llm=llm, ledger=ledger)
            rec = m.inject_with_llm(template, "r", "src/main.rs", src, "target", "integer_overflow_or_sign_cast", "int t(int x){return x+1;}")
            self.assertIsNotNone(rec)
            self.assertEqual(rec.rule_id, "llm:integer_overflow_or_sign_cast")
            self.assertEqual(rec.function, "target")
            self.assertIn("-    x.wrapping_add(1)", rec.patch_diff)
            self.assertIn("+    x.saturating_add(1)", rec.patch_diff)
            system, user = llm.calls[0]
            self.assertIn("integer_overflow_or_sign_cast", system)
            self.assertIn("int t(int x)", user)
            self.assertIn("x.wrapping_add(1)", user)
            self.assertEqual(ledger.totals("r", "fault_injection"), (100, 50))

    def test_llm_unusable_replies_are_ignored(self):
        src = "fn target() {}\n"
        template = PromptTemplate.load(ROOT / "prompts" / "c2rust_semantic_fault_injection.txt")
        for reply in ("no code block", "```rust\nfn target() {}\n```"):
            m = SemanticMutator(llm=self.FakeLlm(reply))
            self.assertIsNone(m.inject_with_llm(template, "r", "a.rs", src, "target", "utf8_lossy_coercion", ""))


class CFunctionTests(unittest.TestCase):
    def test_extracts_c_function(self):
        text = c_function_source(EXAMPLE_C_SRC, "number_lines")
        self.assertTrue(text.startswith("static void number_lines"))
        self.assertTrue(text.rstrip().endswith("}"))
        self.assertIn("unavailable", c_function_source(None, "x"))


if __name__ == "__main__":
    unittest.main()
