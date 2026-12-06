"""Scratch workspace for applying mutant patches to a Rust crate.

One workspace holds a private copy of the crate. Mutants are applied and then
reverted *in place* (restoring the touched files from the pristine crate), so
``cargo`` can reuse its incremental build state between mutants of the same
utility instead of rebuilding from scratch every time.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .dataset import ToolMissingError

_IGNORED = shutil.ignore_patterns("target", ".git", "*.profraw")
_HEADER = re.compile(r"^\+\+\+ (\S+)", re.MULTILINE)


class PatchError(RuntimeError):
    """A patch does not apply cleanly."""


def touched_files(patch_text: str) -> list[str]:
    """Paths named by the ``+++`` headers of a unified diff (prefix not stripped)."""
    return [m.group(1) for m in _HEADER.finditer(patch_text) if m.group(1) != "/dev/null"]


def _strip_candidates(path: str) -> list[str]:
    """Possible crate-relative spellings of a diff path (``a/src/x.rs`` -> ``src/x.rs``)."""
    cands = [path]
    parts = path.split("/", 1)
    if len(parts) == 2 and parts[0] in {"a", "b"}:
        cands.append(parts[1])
    return cands


class Workspace:
    """Private, mutable copy of a crate that can apply and revert patches."""

    def __init__(self, pristine_crate: str | Path, scratch_root: str | Path | None = None):
        self.pristine = Path(pristine_crate).resolve()
        self._tmp = tempfile.mkdtemp(prefix="tlv-ws-", dir=scratch_root)
        self.root = Path(self._tmp) / self.pristine.name
        shutil.copytree(self.pristine, self.root, ignore=_IGNORED)
        self._applied: list[Path] = []

    def close(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def __enter__(self) -> Workspace:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def target_dir(self) -> Path:
        return Path(self._tmp) / "target"

    def _resolve_touched(self, patch_text: str) -> list[Path]:
        out: list[Path] = []
        for raw in touched_files(patch_text):
            for cand in _strip_candidates(raw):
                if (self.root / cand).is_file():
                    out.append(Path(cand))
                    break
        return out

    def apply(self, patch_text: str) -> None:
        """Apply a unified diff to the workspace copy (raises :class:`PatchError`)."""
        if self._applied:
            raise PatchError("a patch is already applied; call revert() first")
        if shutil.which("patch") is None:
            raise ToolMissingError("'patch' not found on PATH (needed to apply mutant patches)")
        last_err = ""
        for strip in ("1", "0"):
            proc = subprocess.run(
                ["patch", f"-p{strip}", "--no-backup-if-mismatch", "-s", "-f"],
                input=patch_text.encode("utf-8"),
                cwd=self.root,
                capture_output=True,
            )
            if proc.returncode == 0:
                self._applied = self._resolve_touched(patch_text)
                return
            last_err = (proc.stdout + proc.stderr).decode("utf-8", "replace")
            self._restore(self._resolve_touched(patch_text))  # undo any partial hunk
        raise PatchError(f"patch does not apply: {last_err.strip()[:400]}")

    def _restore(self, rel_paths: list[Path]) -> None:
        for rel in rel_paths:
            shutil.copy2(self.pristine / rel, self.root / rel)
        for rej in self.root.rglob("*.rej"):
            rej.unlink()
        for orig in self.root.rglob("*.orig"):
            orig.unlink()

    def revert(self) -> None:
        """Undo the applied patch by restoring touched files from the pristine crate."""
        self._restore(self._applied)
        self._applied = []
