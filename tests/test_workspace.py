import tempfile
import unittest
from pathlib import Path

from actor_harness.workspace import PatchError, Workspace, touched_files
from fault_injection.models import unified_diff


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.crate = Path(self._tmp.name) / "crate"
        (self.crate / "src").mkdir(parents=True)
        (self.crate / "src" / "main.rs").write_text("fn main() {\n    let a = 1;\n    let b = 2;\n}\n")
        (self.crate / "target").mkdir()
        (self.crate / "target" / "junk").write_text("x")

    def tearDown(self):
        self._tmp.cleanup()

    def patch(self):
        old = (self.crate / "src" / "main.rs").read_text()
        return unified_diff("src/main.rs", old, old.replace("let a = 1", "let a = 9"))

    def test_apply_and_revert(self):
        with Workspace(self.crate) as ws:
            self.assertFalse((ws.root / "target").exists())  # build artefacts not copied
            ws.apply(self.patch())
            self.assertIn("let a = 9", (ws.root / "src" / "main.rs").read_text())
            ws.revert()
            self.assertIn("let a = 1", (ws.root / "src" / "main.rs").read_text())
            ws.apply(self.patch())  # reusable
        self.assertIn("let a = 1", (self.crate / "src" / "main.rs").read_text())  # pristine untouched

    def test_double_apply_rejected_and_bad_patch_leaves_workspace_clean(self):
        with Workspace(self.crate) as ws:
            ws.apply(self.patch())
            with self.assertRaises(PatchError):
                ws.apply(self.patch())
            ws.revert()
            bad = self.patch().replace("let a = 1", "let a = 5")
            with self.assertRaises(PatchError):
                ws.apply(bad)
            self.assertIn("let a = 1", (ws.root / "src" / "main.rs").read_text())
            self.assertEqual(list(ws.root.rglob("*.rej")), [])

    def test_p0_style_patch_without_prefix(self):
        patch = self.patch().replace("a/src/main.rs", "src/main.rs").replace("b/src/main.rs", "src/main.rs")
        with Workspace(self.crate) as ws:
            ws.apply(patch)
            self.assertIn("let a = 9", (ws.root / "src" / "main.rs").read_text())
            ws.revert()
            self.assertIn("let a = 1", (ws.root / "src" / "main.rs").read_text())

    def test_touched_files(self):
        self.assertEqual(touched_files(self.patch()), ["b/src/main.rs"])


if __name__ == "__main__":
    unittest.main()
