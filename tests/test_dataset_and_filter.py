import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actor_harness import filter_corpus
from actor_harness.config import config_from_dict
from actor_harness.dataset import (
    BuildError,
    UtilityTask,
    build_c_reference,
    discover_tasks,
    load_task,
    load_test_cases,
    parse_cargo_artifact_messages,
)
from actor_harness.filter_corpus import (
    BaselineEntry,
    BaselineManifest,
    case_passes,
    evaluate_task,
    load_manifest,
    save_manifest,
)
from actor_harness.models import ExecutionResult
from tests.helpers import EXAMPLE_C_SRC, ROOT

HAVE_CC = shutil.which("cc") is not None
BENCH = ROOT / "examples" / "mini_bench"


class DiscoveryTests(unittest.TestCase):
    def test_discovers_example_task_and_cases(self):
        tasks = discover_tasks(BENCH)
        self.assertEqual([t.name for t in tasks], ["lnum"])
        self.assertEqual(load_task(BENCH, "lnum").name, "lnum")
        with self.assertRaises(KeyError):
            load_task(BENCH, "nope")
        cases = load_test_cases(tasks[0])
        self.assertGreaterEqual(len(cases), 7)
        basic = next(c for c in cases if c.name == "basic_file")
        self.assertEqual(basic.expected_exit_code, 0)
        self.assertTrue(basic.expected_stdout.startswith(b"     1\talpha\n"))
        self.assertEqual(dict(basic.invocation.files)["a.txt"], b"alpha\nbeta\ngamma\n")

    def test_missing_data_dir(self):
        with self.assertRaises(FileNotFoundError):
            discover_tasks("/no/such/dir")


@unittest.skipUnless(HAVE_CC, "needs a C compiler")
class CBuildTests(unittest.TestCase):
    def test_builds_bare_c_sources_without_makefile(self):
        with tempfile.TemporaryDirectory() as d:
            task = load_task(BENCH, "lnum")
            binary = build_c_reference(task, Path(d) / "out")
            self.assertTrue(binary.is_file())
            self.assertEqual(binary.name, "bin_c")
            # source tree untouched
            self.assertEqual(sorted(p.name for p in EXAMPLE_C_SRC.iterdir()), ["lnum.c"])

    def test_builds_with_makefile(self):
        if shutil.which("make") is None:
            self.skipTest("make missing")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "u"
            (root / "c_src").mkdir(parents=True)
            (root / "c_src" / "prog.c").write_text("int main(void){return 0;}\n")
            (root / "c_src" / "Makefile").write_text("prog: prog.c\n\t$(CC) $(CFLAGS) -o prog prog.c\n")
            task = UtilityTask("prog", root, root / "c_src", root / "rust_crate", root / "tests")
            binary = build_c_reference(task, Path(d) / "out")
            self.assertTrue(binary.is_file())

    def test_compile_error_raises_build_error_with_log(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "u"
            (root / "c_src").mkdir(parents=True)
            (root / "c_src" / "bad.c").write_text("int main(void){ return undefined_symbol; }\n")
            task = UtilityTask("bad", root, root / "c_src", root / "rust_crate", root / "tests")
            with self.assertRaises(BuildError) as ctx:
                build_c_reference(task, Path(d) / "out")
            self.assertIn("undefined_symbol", ctx.exception.log)


class CargoMessageTests(unittest.TestCase):
    def test_parse_artifact_messages(self):
        lines = [
            json.dumps({"reason": "compiler-artifact", "target": {"kind": ["lib"], "name": "dep"}, "executable": None}),
            "not json",
            json.dumps({"reason": "compiler-artifact", "target": {"kind": ["bin"], "name": "a"}, "executable": "/t/release/a"}),
            json.dumps({"reason": "compiler-artifact", "target": {"kind": ["bin"], "name": "b"}, "executable": "/t/release/b"}),
            json.dumps({"reason": "build-finished", "success": True}),
        ]
        text = "\n".join(lines)
        self.assertEqual(parse_cargo_artifact_messages(text), Path("/t/release/b"))
        self.assertEqual(parse_cargo_artifact_messages(text, prefer="a"), Path("/t/release/a"))
        self.assertIsNone(parse_cargo_artifact_messages("nothing here"))


class FilterTests(unittest.TestCase):
    def test_case_passes(self):
        from actor_harness.dataset import CliTestCase
        from actor_harness.models import CliInvocation

        case = CliTestCase("c", CliInvocation.make(), expected_stdout=b"ok", expected_exit_code=0)
        self.assertTrue(case_passes(case, ExecutionResult(0, b"ok"))[0])
        self.assertFalse(case_passes(case, ExecutionResult(1, b"ok"))[0])
        self.assertFalse(case_passes(case, ExecutionResult(0, b"OK"))[0])
        self.assertFalse(case_passes(case, ExecutionResult(None, b"", timed_out=True))[0])

    @unittest.skipUnless(HAVE_CC, "needs a C compiler")
    def test_baseline_accepts_matching_translation_and_rejects_diverging_one(self):
        """Use the C reference as its own 'translation' (accept) and a broken one (reject)."""
        cfg = config_from_dict({})
        task = load_task(BENCH, "lnum")
        with tempfile.TemporaryDirectory() as d:
            build_root = Path(d)

            def fake_rust(task_, out_dir, **kw):  # "Rust" binary == the C reference
                dest = Path(out_dir) / "bin_rust"
                shutil.copy2(Path(out_dir) / "bin_c", dest)
                return dest

            with mock.patch.object(filter_corpus, "build_rust_crate", fake_rust):
                ok = evaluate_task(task, cfg, build_root, run_cargo_tests=False)
            self.assertIsInstance(ok, BaselineEntry)
            self.assertEqual(ok.cargo_test, "skipped")
            self.assertGreaterEqual(ok.n_cli_cases, 7)

            def broken_rust(task_, out_dir, **kw):  # always exits 0 and prints nothing
                dest = Path(out_dir) / "bin_rust"
                dest.write_text("#!/bin/sh\nexit 0\n")
                dest.chmod(0o755)
                return dest

            with mock.patch.object(filter_corpus, "build_rust_crate", broken_rust):
                bad = evaluate_task(task, cfg, build_root, run_cargo_tests=False)
            self.assertIsInstance(bad, filter_corpus.Rejection)
            self.assertEqual(bad.reason, "existing_cli_test_failed")

    @unittest.skipUnless(HAVE_CC, "needs a C compiler")
    def test_test_passing_but_c_divergent_is_rejected(self):
        """Passes its own expectations but differs from C elsewhere -> 'differs_from_c_reference'."""
        cfg = config_from_dict({})
        with tempfile.TemporaryDirectory() as d:
            data = Path(d) / "bench" / "u"
            (data / "c_src").mkdir(parents=True)
            (data / "tests").mkdir()
            (data / "c_src" / "u.c").write_text('#include <stdio.h>\nint main(void){puts("c");return 0;}\n')
            # test expects "x\n" (what the rust fake prints) -> passes expectations, but C prints "c\n"
            (data / "tests" / "t.json").write_text(json.dumps({"name": "t", "expected_stdout_text": "x\n", "expected_exit_code": 0}))
            task = UtilityTask("u", data, data / "c_src", data / "rust_crate", data / "tests")

            def fake_rust(task_, out_dir, **kw):
                dest = Path(out_dir) / "bin_rust"
                dest.write_text('#!/bin/sh\necho x\n')
                dest.chmod(0o755)
                return dest

            with mock.patch.object(filter_corpus, "build_rust_crate", fake_rust):
                res = evaluate_task(task, cfg, Path(d) / "b", run_cargo_tests=False)
            self.assertEqual(res.reason, "differs_from_c_reference")

    def test_manifest_roundtrip_uses_relative_paths(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            (base / "build").mkdir()
            entry = BaselineEntry("u", str(base / "c"), str(base / "r"), str(base / "t"), str(base / "build/bin_c"), str(base / "build/bin_rust"), 3, "passed")
            man = BaselineManifest("b", [entry], [filter_corpus.Rejection("v", "c_build_failed", "x")], {"python": "3"}, "now")
            path = save_manifest(man, base / "data" / "manifest.json")
            raw = json.loads(path.read_text())
            self.assertEqual(raw["accepted"][0]["c_bin"], "../build/bin_c")
            self.assertEqual((raw["n_accepted"], raw["n_rejected"]), (1, 1))
            back = load_manifest(path)
            self.assertEqual(back.accepted[0].c_bin, str((base / "build/bin_c").resolve()))
            self.assertEqual(back.rejected[0].reason, "c_build_failed")

    def test_manifest_schema_version_checked(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "m.json"
            p.write_text(json.dumps({"schema_version": 99}))
            with self.assertRaises(ValueError):
                load_manifest(p)


if __name__ == "__main__":
    unittest.main()
