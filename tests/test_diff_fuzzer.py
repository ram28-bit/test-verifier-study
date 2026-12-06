import json
import random
import tempfile
import unittest
from pathlib import Path

from actor_harness.cli_runner import OracleConfig
from actor_harness.config import Tier2Config
from actor_harness.llm import LlmLedger, LlmResponse, PromptTemplate
from actor_harness.models import CliInvocation
from tests.helpers import ROOT, make_script
from verifiers.diff_fuzzer import (
    DiffFuzzer,
    FlagSpec,
    FuzzCorpus,
    FuzzTrace,
    builtin_seeds,
    derive_checks,
    generate_llm_seeds,
    load_seed_file,
    merge_flags,
    minimize_counterexample,
    mutate_bytes,
    parse_getopt,
    parse_help_flags,
    parse_seed_response,
)

CFG = Tier2Config(input_budgets=[10, 50, 200], time_budgets_sec=[0.05, 60.0], seed=7)

# Reference: echoes stdin; Rust "mutant": lossy-decodes it (the classic C->Rust bug).
C_PROG = "sys.stdout.buffer.write(sys.stdin.buffer.read())"
LOSSY = "sys.stdout.buffer.write(sys.stdin.buffer.read().decode('utf-8', 'replace').encode())"


class ParsingTests(unittest.TestCase):
    def test_help_flags(self):
        text = "Usage: tool [OPTION]...\n  -n, --number=NUM   count\n  -v, --verbose\n  -o FILE  output\n  --width <N>  w\n"
        flags = {f.name: f.takes_arg for f in parse_help_flags(text)}
        self.assertEqual(flags["-v"], False)
        self.assertEqual(flags["--verbose"], False)
        self.assertEqual(flags["--number"], True)
        self.assertEqual(flags["-o"], True)
        self.assertEqual(flags["--width"], True)

    def test_getopt(self):
        src = 'while ((c = getopt(argc, argv, "abn:o:")) != -1) {}\n' \
              'static struct option lo[] = { {"verbose", no_argument, 0, 1}, {"width", required_argument, 0, 2} };'
        flags = {f.name: f.takes_arg for f in parse_getopt(src)}
        self.assertEqual(flags, {"-a": False, "-b": False, "-n": True, "-o": True, "--verbose": False, "--width": True})
        merged = merge_flags([FlagSpec("-a", False)], [FlagSpec("-a", True), FlagSpec("-z")])
        self.assertEqual([(f.name, f.takes_arg) for f in merged], [("-a", True), ("-z", False)])


class SeedTests(unittest.TestCase):
    def test_builtin_seeds_cover_the_planned_edge_cases(self):
        seeds = builtin_seeds([FlagSpec("-n", True), FlagSpec("-v")])
        stdins = {s.stdin for s in seeds}
        for must in (b"", b"\xff\xfe\n", b"\x80\x81\x82\n", b"a\x00b\n", b"x" * 5000 + b"\n"):
            self.assertIn(must, stdins)
        argvs = [s.argv for s in seeds]
        self.assertIn((b"-n", b"2147483647"), argvs)
        self.assertIn((b"-n", b"-2147483648"), argvs)
        self.assertTrue(any(len(s.files) >= 2 for s in seeds))  # multi-file => state-reset coverage
        self.assertEqual(len({s.fingerprint() for s in seeds}), len(seeds))

    def test_parse_seed_response_tolerates_bad_entries(self):
        reply = 'text\n```json\n[{"description":"ok","argv":["-n"],"stdin_hex":"ff"}, {"argv":"bad"}, {"stdin_hex":"zz"}]\n```'
        seeds = parse_seed_response(reply)
        self.assertEqual(len(seeds), 1)
        self.assertEqual(seeds[0].stdin, b"\xff")

    def test_llm_seed_generation_is_cached_and_ledgered(self):
        class Fake:
            calls = 0

            def complete(self, system, user, *, max_tokens=4000):
                Fake.calls += 1
                assert "tool" in user and "HELP-TEXT" in user and "MAIN-SRC" in user
                return LlmResponse('```json\n[{"argv":["-x"],"stdin_hex":"80"}]\n```', 10, 5)

        template = PromptTemplate.load(ROOT / "prompts" / "cli_differential_fuzz_grammar_gen.txt")
        with tempfile.TemporaryDirectory() as d:
            cache, ledger = Path(d) / "seeds" / "tool.json", LlmLedger()
            kw = dict(utility="tool", help_text="HELP-TEXT", c_main_source="MAIN-SRC", cache_path=cache, ledger=ledger)
            a = generate_llm_seeds(Fake(), template, **kw)
            b = generate_llm_seeds(Fake(), template, **kw)
            self.assertEqual(a, b)
            self.assertEqual(Fake.calls, 1)  # second call served from the cache
            self.assertEqual(ledger.totals("tool", "fuzz_grammar"), (10, 5))
            self.assertEqual(load_seed_file(cache), a)


class MutationTests(unittest.TestCase):
    def test_deterministic_and_mutating(self):
        mk = lambda: mutate_bytes(b"hello world\n", random.Random(5), CFG)
        self.assertEqual(mk(), mk())
        self.assertTrue(any(mutate_bytes(b"hello\n", random.Random(i), CFG) != b"hello\n" for i in range(20)))
        self.assertIsInstance(mutate_bytes(b"", random.Random(1), CFG), bytes)

    def test_injection_probabilities(self):
        always = Tier2Config(inject_invalid_utf8_prob=1.0, inject_nul_byte_prob=1.0, byte_mutation_rate=0.0)
        never = Tier2Config(inject_invalid_utf8_prob=0.0, inject_nul_byte_prob=0.0, byte_mutation_rate=0.0)
        outs = [mutate_bytes(b"abcdef\n", random.Random(i), always) for i in range(50)]
        self.assertTrue(all(b"\x00" in o for o in outs))
        self.assertTrue(any(any(b >= 0x80 for b in o) for o in outs))
        quiet = [mutate_bytes(b"abcdef\n", random.Random(i), never) for i in range(200)]
        self.assertFalse(all(b"\x00" in o for o in quiet))

    def test_corpus_stream_is_deterministic_indexable_and_seeds_come_first(self):
        seeds = builtin_seeds()
        c1, c2 = FuzzCorpus(seeds, CFG), FuzzCorpus(seeds, CFG)
        n = len(c1.seeds) + 30
        self.assertEqual(c1.inputs(n), c2.inputs(n))
        self.assertEqual(c1.input_at(n - 1), c1.inputs(n)[-1])
        self.assertEqual(c1.inputs(len(c1.seeds)), c1.seeds)
        self.assertNotEqual(c1.inputs(n), FuzzCorpus(seeds, Tier2Config(seed=8)).inputs(n))
        self.assertTrue(all(b"\x00" not in a for inv in c1.inputs(n + 200) for a in inv.argv))
        self.assertEqual(len(FuzzCorpus([], CFG).seeds), 1)


class CampaignTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        d = Path(self._tmp.name)
        self.c = make_script(d, "c", C_PROG)
        self.same = make_script(d, "same", C_PROG)
        self.lossy = make_script(d, "lossy", LOSSY)
        self.corpus = FuzzCorpus(builtin_seeds(), CFG)
        self.oracle = OracleConfig(timeout_sec=5)

    def tearDown(self):
        self._tmp.cleanup()

    def test_equivalent_translation_is_never_caught(self):
        with DiffFuzzer(self.c, self.corpus, self.oracle) as f:
            t = f.run_campaign(self.same, 40, 60)
        self.assertFalse(t.caught)
        self.assertEqual((t.executed, t.stopped_by), (40, "budget"))
        self.assertEqual(len(t.cum_wall_ms), 40)
        self.assertTrue(all(b >= a for a, b in zip(t.cum_wall_ms, t.cum_wall_ms[1:])))

    def test_lossy_utf8_mutant_is_caught_at_first_invalid_byte_input(self):
        with DiffFuzzer(self.c, self.corpus, self.oracle) as f:
            t = f.run_campaign(self.lossy, 200, 60)
            self.assertTrue(t.caught)
            self.assertEqual(t.stopped_by, "catch")
            self.assertEqual(t.executed, t.catch_index)
            first_bad = next(i for i, inv in enumerate(self.corpus.inputs(200), 1) if any(b >= 0x80 for b in inv.stdin))
            self.assertEqual(t.catch_index, first_bad)
            self.assertEqual(t.divergence.kind, "stdout")
            small = minimize_counterexample(t.counterexample, lambda inv: f.diverges(self.lossy, inv) is not None)
            self.assertLessEqual(small.size_bytes(), t.counterexample.size_bytes())
            self.assertEqual(len(small.stdin), 1)
            self.assertGreaterEqual(small.stdin[0], 0x80)
            self.assertEqual(small.argv, ())

    def test_c_results_are_cached_across_mutants(self):
        with DiffFuzzer(self.c, self.corpus, self.oracle) as f:
            f.run_campaign(self.same, 15, 60)
            cached = dict(f._c_cache)
            f.run_campaign(self.lossy, 15, 60)
            self.assertTrue(all(f._c_cache[k] is v for k, v in cached.items()))  # same objects, not re-run

    def test_wall_clock_cap(self):
        with DiffFuzzer(self.c, self.corpus, self.oracle) as f:
            t = f.run_campaign(self.same, 10_000, 0.15)
        self.assertEqual(t.stopped_by, "time")
        self.assertLess(t.executed, 10_000)


class CheckpointTests(unittest.TestCase):
    def trace(self, executed, catch=None, step=10.0):
        t = FuzzTrace(executed=executed)
        t.cum_wall_ms = [step * (i + 1) for i in range(executed)]
        t.cum_user_ms = [step * 0.5 * (i + 1) for i in range(executed)]
        t.cum_sys_ms = [step * 0.1 * (i + 1) for i in range(executed)]
        if catch:
            t.catch_index, t.stopped_by = catch, "catch"
        return t

    def by_tier(self, trace):
        return {c.budget_tier: c for c in derive_checks(trace, CFG)}

    def test_prefix_property_for_input_budgets(self):
        r = self.by_tier(self.trace(37, catch=37))
        self.assertFalse(r["inputs:10"].caught)
        self.assertEqual(r["inputs:10"].inputs_executed, 10)
        self.assertEqual(r["inputs:10"].wall_clock_ms, 100.0)  # cost of the first 10 inputs
        for tier in ("inputs:50", "inputs:200"):
            self.assertTrue(r[tier].caught)
            self.assertEqual(r[tier].inputs_to_catch, 37)
            self.assertEqual(r[tier].wall_clock_ms, 370.0)  # stops paying at the catch
            self.assertEqual(r[tier].time_to_catch_ms, 370.0)

    def test_time_budgets(self):
        r = self.by_tier(self.trace(37, catch=37))  # catch at 370 ms
        self.assertFalse(r["seconds:0.05"].caught)  # 50 ms cap < 370 ms
        self.assertEqual(r["seconds:0.05"].inputs_executed, 5)
        self.assertTrue(r["seconds:60"].caught)

    def test_uncaught_campaign_and_time_cap_status(self):
        r = self.by_tier(self.trace(200))
        self.assertTrue(all(c.caught is False and c.status == "escaped" for c in r.values() if c.budget_tier.startswith("inputs")))
        capped = self.trace(30)
        capped.stopped_by = "time"
        r = self.by_tier(capped)
        self.assertEqual(r["inputs:200"].status, "exhausted_time_cap")
        self.assertEqual(r["inputs:10"].status, "escaped")

    def test_monotone_recall_over_budgets(self):
        for catch in (None, 3, 11, 120):
            r = self.by_tier(self.trace(200 if catch is None else catch, catch=catch))
            seq = [bool(r[f"inputs:{n}"].caught) for n in (10, 50, 200)]
            self.assertEqual(seq, sorted(seq))


class MinimizerTests(unittest.TestCase):
    def test_minimizes_argv_and_stdin(self):
        inv = CliInvocation.make(["-a", "-BAD", "-b"], b"xxxxxxxxxxxxxxBxxxxxxxxxxxxxx" * 5)
        small = minimize_counterexample(inv, lambda i: b"-BAD" in i.argv and b"B" in i.stdin)
        self.assertEqual(small.argv, (b"-BAD",))
        self.assertEqual(small.stdin, b"B")

    def test_run_budget_is_respected(self):
        calls = []
        inv = CliInvocation.make(stdin=b"a" * 500)
        minimize_counterexample(inv, lambda i: calls.append(1) or True, max_runs=10)
        self.assertLessEqual(len(calls), 10)


if __name__ == "__main__":
    unittest.main()
