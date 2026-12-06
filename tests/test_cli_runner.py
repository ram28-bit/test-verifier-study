"""Oracle tests on mock binaries (build prompt 01, section 5)."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from actor_harness.cli_runner import (
    CliOracleRunner,
    Executor,
    OracleConfig,
    compare_executions,
    exit_class,
    first_divergent_offset,
    run_cli_pair,
)
from actor_harness.models import CliInvocation, ExecutionResult, InvocationError
from tests.helpers import make_script, write_stdout


class OracleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_detects_single_byte_utf8_replacement_divergence(self):
        c = make_script(self.dir, "c", write_stdout(b"\xff\n"))
        rust = make_script(self.dir, "r", write_stdout(b"\xef\xbf\xbd\n"))
        out = run_cli_pair(c, rust, CliInvocation.make(["x"]))
        self.assertFalse(out.equivalent)
        self.assertFalse(out.stdout_match)
        d = out.primary_divergence
        self.assertEqual(d.kind, "stdout")
        self.assertEqual(d.first_divergent_offset, 0)
        self.assertTrue(d.c_snippet_hex.startswith("ff0a"))
        self.assertTrue(d.rust_snippet_hex.startswith("efbfbd0a"))

    def test_detects_exit_code_mismatch(self):
        c = make_script(self.dir, "c", write_stdout(b"ok\n", 0))
        rust = make_script(self.dir, "r", write_stdout(b"ok\n", 1))
        out = run_cli_pair(c, rust, CliInvocation.make())
        self.assertTrue(out.stdout_match)
        self.assertFalse(out.exit_code_match)
        d = out.primary_divergence
        self.assertEqual((d.kind, d.c_exit, d.rust_exit, d.exit_code_delta), ("exit_code", 0, 1, 1))

    def test_detects_output_file_byte_mismatch(self):
        c = make_script(self.dir, "c", "open('out.bin','wb').write(b'\\x00\\x01')")
        rust = make_script(self.dir, "r", "open('out.bin','wb').write(b'\\x00\\x02')")
        out = run_cli_pair(c, rust, CliInvocation.make())
        self.assertFalse(out.fs_side_effects_match)
        self.assertEqual(out.primary_divergence.kind, "fs")
        self.assertIn("out.bin", out.primary_divergence.note)

    def test_identical_binaries_are_equivalent(self):
        prog = make_script(self.dir, "p", "sys.stdout.buffer.write(sys.stdin.buffer.read()[::-1])")
        out = run_cli_pair(prog, prog, CliInvocation.make(stdin=b"\x00abc\xff"))
        self.assertTrue(out.equivalent)
        self.assertEqual(out.divergences, [])

    def test_fixture_files_and_stdin_reach_both_binaries(self):
        prog = make_script(self.dir, "p", "sys.stdout.buffer.write(open(sys.argv[1],'rb').read() + sys.stdin.buffer.read())")
        inv = CliInvocation.make(["in.txt"], stdin=b"S", files={"in.txt": b"F"})
        with Executor() as ex:
            res = ex.execute(prog, inv)
        self.assertEqual(res.stdout, b"FS")
        self.assertIn("in.txt", res.fs_hashes)

    def test_same_workdir_path_for_both_binaries(self):
        prog = make_script(self.dir, "p", "sys.stdout.write(os.getcwd())")
        with CliOracleRunner() as runner:
            self.assertTrue(runner.run_pair(prog, prog, CliInvocation.make()).equivalent)
            a = runner.execute(prog, CliInvocation.make()).stdout
            b = runner.execute(prog, CliInvocation.make()).stdout
        self.assertEqual(a, b)

    @unittest.skipUnless(shutil.which("cc"), "needs a C compiler (a script cannot observe its real argv[0])")
    def test_argv0_is_canonical(self):
        src = self.dir / "a.c"
        src.write_text('#include <stdio.h>\nint main(int c, char **v) { fputs(v[0], stdout); return 0; }\n')
        bins = []
        for name in ("binary_a", "binary_b"):
            out = self.dir / name
            subprocess.run(["cc", "-o", str(out), str(src)], check=True)
            bins.append(out)
        with Executor() as ex:
            self.assertEqual(ex.execute(bins[0], CliInvocation.make()).stdout, b"prog")
        self.assertTrue(run_cli_pair(bins[0], bins[1], CliInvocation.make()).equivalent)

    def test_stderr_modes(self):
        c = make_script(self.dir, "c", "sys.stderr.write('usage: a'); sys.exit(2)")
        r = make_script(self.dir, "r", "sys.stderr.write('usage: b'); sys.exit(2)")
        lenient = run_cli_pair(c, r, CliInvocation.make(), OracleConfig(require_byte_identical_stderr=False))
        strict = run_cli_pair(c, r, CliInvocation.make(), OracleConfig(require_byte_identical_stderr=True))
        self.assertTrue(lenient.equivalent)
        self.assertFalse(strict.equivalent)
        self.assertEqual(strict.primary_divergence.kind, "stderr")

    def test_timeout_one_side_is_divergence_both_sides_inconclusive(self):
        slow = make_script(self.dir, "slow", "import time; time.sleep(30)")
        fast = make_script(self.dir, "fast", write_stdout(b""))
        cfg = OracleConfig(timeout_sec=0.3)
        out = run_cli_pair(fast, slow, CliInvocation.make(), cfg)
        self.assertFalse(out.equivalent)
        self.assertEqual(out.primary_divergence.kind, "timeout")
        both = run_cli_pair(slow, slow, CliInvocation.make(), cfg)
        self.assertTrue(both.equivalent)
        self.assertTrue(both.inconclusive)

    def test_resource_usage_is_measured(self):
        prog = make_script(self.dir, "p", "sum(range(300000))")
        with Executor() as ex:
            res = ex.execute(prog, CliInvocation.make())
        self.assertGreater(res.wall_ms, 0)
        self.assertGreater(res.peak_rss_mb, 1.0)
        self.assertGreaterEqual(res.cpu_user_ms + res.cpu_sys_ms, 1.0)

    def test_runaway_output_is_capped_not_fatal(self):
        prog = make_script(self.dir, "p", "sys.stdout.buffer.write(b'A' * (1 << 20)); sys.stdout.flush()")
        with Executor() as ex:
            self.assertEqual(len(ex.execute(prog, CliInvocation.make()).stdout), 1 << 20)

    def test_signal_exit_is_negative(self):
        prog = make_script(self.dir, "p", "import signal; os.kill(os.getpid(), signal.SIGTERM)")
        with Executor() as ex:
            res = ex.execute(prog, CliInvocation.make())
        self.assertLess(res.returncode, 0)
        self.assertEqual(exit_class(res.returncode), "signal")


class HelperTests(unittest.TestCase):
    def test_first_divergent_offset(self):
        self.assertIsNone(first_divergent_offset(b"abc", b"abc"))
        self.assertEqual(first_divergent_offset(b"abc", b"abd"), 2)
        self.assertEqual(first_divergent_offset(b"abc", b"abcdef"), 3)
        self.assertEqual(first_divergent_offset(b"", b"x"), 0)
        big = b"a" * 10000
        self.assertEqual(first_divergent_offset(big, big[:9000] + b"b" + big[9001:]), 9000)

    def test_exit_class(self):
        self.assertEqual([exit_class(x) for x in (None, 0, 1, 255, -9)], ["timeout", "ok", "error", "error", "signal"])

    def test_compare_executions_is_pure(self):
        a = ExecutionResult(0, b"x", b"", fs_hashes={})
        b = ExecutionResult(0, b"x", b"warn", fs_hashes={})
        self.assertTrue(compare_executions(a, b, OracleConfig()).equivalent)
        self.assertFalse(compare_executions(a, b, OracleConfig(require_byte_identical_stderr=True)).equivalent)


class InvocationTests(unittest.TestCase):
    def test_non_utf8_argv_roundtrip(self):
        inv = CliInvocation.make([b"\xff\x61", "plain"], b"\x00\xff", {"d/f.bin": b"\x80"})
        again = CliInvocation.from_dict(inv.to_dict())
        self.assertEqual(again, inv)
        self.assertEqual(again.fingerprint(), inv.fingerprint())
        self.assertEqual(hash(again), hash(inv))

    def test_validation(self):
        with self.assertRaises(InvocationError):
            CliInvocation.make([b"a\x00b"])
        for bad in ("../escape", "/abs", ""):
            with self.assertRaises(InvocationError):
                CliInvocation.make(files={bad: b""})
        for bad in ({"stdin_hex": "zz"}, {"argv": "oops"}, {"files": ["a"]}, {"argv": [1]}):
            with self.assertRaises(InvocationError, msg=str(bad)):
                CliInvocation.from_dict(bad)

    def test_schema_variants(self):
        inv = CliInvocation.from_dict({"argv": ["a", {"hex": "ff"}], "stdin_text": "hi", "files": {"t": {"text": "x"}, "h": "0001"}})
        self.assertEqual(inv.argv, (b"a", b"\xff"))
        self.assertEqual(inv.stdin, b"hi")
        self.assertEqual(dict(inv.files), {"t": b"x", "h": b"\x00\x01"})


if __name__ == "__main__":
    unittest.main()
