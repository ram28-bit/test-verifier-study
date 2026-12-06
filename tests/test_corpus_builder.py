import json
import tempfile
import unittest
from pathlib import Path

from actor_harness.config import config_from_dict
from actor_harness.dataset import BuildError
from actor_harness.filter_corpus import BaselineEntry
from fault_injection.corpus_builder import CorpusBuilder, write_index
from fault_injection.models import MutantRecord, read_records, unified_diff, write_records
from tests.helpers import EXAMPLE_C_SRC, EXAMPLE_CRATE


class FakeCoverage:
    def __init__(self, cov):
        self.cov = cov

    def covered_lines(self, crate_dir, cases):
        return self.cov


def entry(tmp: str) -> BaselineEntry:
    return BaselineEntry("lnum", str(EXAMPLE_C_SRC), str(EXAMPLE_CRATE), str(EXAMPLE_CRATE.parent / "tests"),
                         "/x/bin_c", "/x/bin_rust", 7, "passed")


def no_cargo_mutants(crate, repo, k, seed):
    return [], 0


class CorpusBuilderTests(unittest.TestCase):
    def cfg(self, **fi):
        return config_from_dict({"fault_injection": {"semantic_mutants_per_category": 2, "max_cargo_mutants_per_repo": 0, **fi}})

    def test_keeps_compiling_covered_mutants_up_to_quota(self):
        builds = []
        b = CorpusBuilder(self.cfg(filter_uncovered_lines=False), build_fn=lambda ws: builds.append(1), cargo_mutants_fn=no_cargo_mutants)
        with tempfile.TemporaryDirectory() as d:
            recs, rep = b.build_repo(entry(d))
        self.assertEqual(rep.dropped_not_compiling, 0)
        self.assertTrue(all(r.compiles for r in recs))
        counts = {}
        for r in recs:
            counts[r.fault_category] = counts.get(r.fault_category, 0) + 1
        self.assertTrue(all(v <= 2 for v in counts.values()), counts)
        self.assertEqual(len(builds), len(recs))
        self.assertFalse(rep.coverage_checked)
        self.assertTrue(all(r.covered is None for r in recs))

    def test_non_compiling_mutants_are_dropped_and_workspace_reverted(self):
        seen = []

        def build(ws):
            text = (ws.root / "src" / "main.rs").read_text()
            seen.append(text)
            if "saturating_sub" in text or "wrapping" in text:
                raise BuildError("boom")

        b = CorpusBuilder(self.cfg(filter_uncovered_lines=False), build_fn=build, cargo_mutants_fn=no_cargo_mutants)
        recs, rep = b.build_repo(entry("."))
        self.assertGreater(rep.dropped_not_compiling, 0)
        self.assertFalse(any("saturating_add" in r.patch_diff and "+" in r.patch_diff and r.rule_id == "int.wrapping_to_saturating" for r in recs))
        original = (EXAMPLE_CRATE / "src" / "main.rs").read_text()
        self.assertTrue(all(s != original for s in seen))  # every build saw a mutated tree

    def test_uncovered_lines_are_filtered(self):
        original = (EXAMPLE_CRATE / "src" / "main.rs").read_text().splitlines()
        exit_line = next(i for i, l in enumerate(original, 1) if "process::exit(2)" in l)
        cov = {"src/main.rs": {exit_line}}  # only the invalid-option exit line is executed
        b = CorpusBuilder(self.cfg(), coverage=FakeCoverage(cov), build_fn=lambda ws: None, cargo_mutants_fn=no_cargo_mutants)
        recs, rep = b.build_repo(entry("."))
        self.assertTrue(rep.coverage_checked)
        self.assertGreater(rep.dropped_uncovered, 0)
        self.assertTrue(recs and all(r.covered for r in recs))
        self.assertTrue(all(r.line_number == exit_line for r in recs))

    def test_unavailable_coverage_keeps_mutants_but_flags_it(self):
        b = CorpusBuilder(self.cfg(), coverage=FakeCoverage(None), build_fn=lambda ws: None, cargo_mutants_fn=no_cargo_mutants)
        recs, rep = b.build_repo(entry("."))
        self.assertFalse(rep.coverage_checked)
        self.assertTrue(recs and all(r.covered is None for r in recs))
        self.assertTrue(any("coverage unavailable" in n for n in rep.notes))

    def test_cargo_mutants_failure_does_not_abort(self):
        def boom(*a):
            raise RuntimeError("cargo-mutants missing")

        b = CorpusBuilder(self.cfg(max_cargo_mutants_per_repo=3, filter_uncovered_lines=False), build_fn=lambda ws: None, cargo_mutants_fn=boom)
        recs, rep = b.build_repo(entry("."))
        self.assertTrue(recs)
        self.assertTrue(any("cargo-mutants unavailable" in n for n in rep.notes))

    def test_cargo_mutants_pool_is_capped(self):
        old = (EXAMPLE_CRATE / "src" / "main.rs").read_text()
        fake = [MutantRecord(f"lnum-cm-{i}", "lnum", "cargo_mutants", "cargo_mutants_operator", "src/main.rs", 1, unified_diff("src/main.rs", old, old.replace("fn main", f"fn main /*{i}*/")))
                for i in range(10)]
        b = CorpusBuilder(self.cfg(max_cargo_mutants_per_repo=3, filter_uncovered_lines=False), build_fn=lambda ws: None,
                          cargo_mutants_fn=lambda *a: (fake, 0))
        recs, _ = b.build_repo(entry("."))
        self.assertEqual(sum(r.source == "cargo_mutants" for r in recs), 3)

    def test_write_and_read_roundtrip_and_index(self):
        b = CorpusBuilder(self.cfg(filter_uncovered_lines=False), build_fn=lambda ws: None, cargo_mutants_fn=no_cargo_mutants)
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            reports = b.build_all([entry(d)], out)
            recs = read_records(out, "lnum")
            self.assertEqual(len(recs), reports["lnum"].kept)
            self.assertTrue(all(r.patch_diff.startswith("--- a/") for r in recs))
            index = [json.loads(l) for l in (out / "index.jsonl").read_text().splitlines()]
            self.assertEqual(len(index), len(recs))
            self.assertNotIn("patch_diff", index[0])
            # a second repo's metadata survives a rebuild of the first
            write_records(recs[:1], out, "other")
            b.build_all([entry(d)], out, only=["lnum"])
            self.assertEqual(write_index(out), len(recs) + 1)


if __name__ == "__main__":
    unittest.main()
