import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from actor_harness.cli import build_parser, main
from tests.helpers import CONFIG_PATH


class CliTests(unittest.TestCase):
    def test_every_subcommand_is_registered_with_required_args(self):
        p = build_parser()
        for argv in (["doctor"], ["baseline"], ["inject"], ["evaluate", "--run-id", "r"], ["analyze", "--run-id", "r"],
                     ["optimize", "--run-id", "r"], ["kani-harness", "u", "src/main.rs", "f"]):
            self.assertTrue(callable(p.parse_args(argv).func), argv)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            p.parse_args(["evaluate"])  # --run-id is mandatory
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            p.parse_args([])

    def test_doctor_reports_tools_and_exit_code(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main(["--config", str(CONFIG_PATH), "doctor"])
        text = buf.getvalue()
        self.assertIn("cargo", text)
        self.assertIn("benchmark data dir", text)
        self.assertIn(code, (0, 1))

    def test_bad_config_gives_clean_error_not_traceback(self):
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "bad.yaml"
            bad.write_text("benchmark:\n  nonsense: 1\n")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(main(["--config", str(bad), "doctor"]), 2)
            self.assertIn("unknown key", err.getvalue())
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(main(["--config", str(Path(d) / "missing.yaml"), "doctor"]), 2)

    def test_missing_manifest_is_a_clean_error(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(main(["--config", str(CONFIG_PATH), "inject"]), 2)
        self.assertIn("error:", err.getvalue())


if __name__ == "__main__":
    unittest.main()
