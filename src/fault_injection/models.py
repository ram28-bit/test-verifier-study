"""Shared model for one materialised fault (mutant)."""

from __future__ import annotations

import difflib
import hashlib
import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

SOURCE_CARGO_MUTANTS = "cargo_mutants"
SOURCE_SEMANTIC = "semantic_injector"


@dataclass
class MutantRecord:
    """Metadata for one fault, matching the schema in docs/DATA_FORMAT.md."""

    mutant_id: str
    repo_name: str
    source: str  # cargo_mutants | semantic_injector
    fault_category: str
    target_file: str
    line_number: int
    patch_diff: str
    end_line: int | None = None
    function: str | None = None
    rule_id: str | None = None
    description: str = ""
    compiles: bool | None = None
    covered: bool | None = None  # None = coverage not checked
    patch_path: str | None = None

    def to_dict(self, *, include_patch: bool = True) -> dict[str, Any]:
        d = asdict(self)
        if not include_patch:
            d.pop("patch_diff")
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> MutantRecord:
        known = {f.name for f in fields(cls)}
        data = {k: v for k, v in d.items() if k in known}
        data.setdefault("patch_diff", "")
        return cls(**data)


def make_mutant_id(repo: str, source: str, patch_text: str) -> str:
    """Deterministic id derived from the patch content."""
    tag = "cm" if source == SOURCE_CARGO_MUTANTS else "sem"
    digest = hashlib.sha1(patch_text.encode("utf-8")).hexdigest()[:10]
    return f"{repo}-{tag}-{digest}"


def unified_diff(relative_path: str, old: str, new: str) -> str:
    """``git``-style unified diff with ``a/`` and ``b/`` prefixes (apply with ``-p1``)."""
    rel = relative_path.replace("\\", "/")
    lines = difflib.unified_diff(
        old.splitlines(keepends=True),
        new.splitlines(keepends=True),
        fromfile=f"a/{rel}",
        tofile=f"b/{rel}",
        n=3,
    )
    out = []
    for line in lines:
        out.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(out)


def write_records(records: list[MutantRecord], out_dir: Path, repo: str) -> None:
    """Write ``<id>.patch`` files plus ``metadata.jsonl`` for one repository."""
    repo_dir = out_dir / repo
    repo_dir.mkdir(parents=True, exist_ok=True)
    for old in repo_dir.glob("*.patch"):
        old.unlink()
    with open(repo_dir / "metadata.jsonl", "w", encoding="utf-8") as meta:
        for rec in records:
            patch = repo_dir / f"{rec.mutant_id}.patch"
            patch.write_text(rec.patch_diff, encoding="utf-8", newline="\n")
            rec.patch_path = str(patch)
            meta.write(json.dumps(rec.to_dict(include_patch=False), sort_keys=True) + "\n")


def read_records(out_dir: Path, repo: str) -> list[MutantRecord]:
    """Load a repository's mutants (patch text re-read from the ``.patch`` files)."""
    meta = out_dir / repo / "metadata.jsonl"
    records = []
    if not meta.exists():
        return records
    for line in meta.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = MutantRecord.from_dict(json.loads(line))
        patch = out_dir / repo / f"{rec.mutant_id}.patch"
        rec.patch_diff = patch.read_text(encoding="utf-8")
        records.append(rec)
    return records
