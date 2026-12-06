import unittest

from fault_injection.rust_source import SourceView, mask_non_code


class MaskTests(unittest.TestCase):
    def test_masks_comments_and_literals_but_keeps_length_and_lines(self):
        src = 'let a = "x(y)"; // fn bad() {\nlet b = b\'{\'; /* ( */ let c = 1;\n'
        masked, code = mask_non_code(src)
        self.assertEqual(len(masked), len(src))
        self.assertEqual(masked.count("\n"), src.count("\n"))
        self.assertNotIn("bad", masked)
        self.assertEqual(masked.count("("), 0)
        self.assertEqual(masked.count("{"), 0)
        self.assertIn("let c = 1;", masked)
        self.assertEqual(code[src.index("let a")], 1)
        self.assertEqual(code[src.index("bad")], 0)

    def test_raw_strings_nested_comments_escapes_and_lifetimes(self):
        src = 'let r = r#"a "quote" ) b"#; /* a /* nested ) */ still */ let s = "q\\" )"; fn f<\'a>(x: &\'a str) {}'
        masked, _ = mask_non_code(src)
        self.assertNotIn("quote", masked)
        self.assertNotIn("nested", masked)
        self.assertIn("fn f<'a>(x: &'a str) {}", masked)  # lifetimes are code
        self.assertEqual(masked.count(")"), 1)

    def test_char_literals(self):
        masked, _ = mask_non_code("let a = '('; let b = '\\''; let c = '\\u{29}'; let d = ')';")
        self.assertNotIn("(", masked.replace("let", ""))
        self.assertEqual(masked.count(")"), 0)


class StructureTests(unittest.TestCase):
    SRC = """
fn outer(x: u32) -> u32 {
    for i in 0..3 { let _ = i; }
    helper(x)
}
impl Display for Thing { fn fmt(&self) {} }
#[cfg(test)]
mod tests {
    #[test]
    fn t() { assert!(true); }
}
fn helper(x: u32) -> u32 { while false { break; } x }
"""

    def setUp(self):
        self.v = SourceView(self.SRC)

    def test_functions_and_enclosing(self):
        names = [f.name for f in self.v.functions]
        self.assertEqual(names, ["outer", "fmt", "t", "helper"])
        self.assertEqual(self.v.enclosing_fn(self.SRC.index("helper(x)")), "outer")

    def test_loops_exclude_impl_for(self):
        self.assertEqual(len(self.v.loop_bodies), 2)  # for + while, not `impl .. for ..`
        self.assertIsNotNone(self.v.innermost_loop(self.SRC.index("let _ = i")))
        self.assertIsNone(self.v.innermost_loop(self.SRC.index("helper(x)")))

    def test_test_code_ranges(self):
        self.assertTrue(self.v.in_test_code(self.SRC.index("assert!")))
        self.assertFalse(self.v.in_test_code(self.SRC.index("helper(x)")))

    def test_line_col_and_calls(self):
        self.assertEqual(self.v.line_col(0), (1, 1))
        self.assertEqual(self.v.line_col(self.SRC.index("fn outer")), (2, 1))
        calls = list(self.v.calls("helper", method=False))
        self.assertEqual(len(calls), 1)
        _, o, c = calls[0]
        self.assertEqual(self.SRC[o + 1 : c], "x")


if __name__ == "__main__":
    unittest.main()
