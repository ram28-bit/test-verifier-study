"""``cargo-mutants`` orchestration.

Runs ``cargo mutants --list --json`` (cargo-mutants >= 26.2 includes a unified
``diff`` per mutant in the listing), parses the result, and draws a
deterministic stratified sample.

Fault classes assigned to cargo-mutants mutants (by cargo-mutants "genre"):

``cargo_mutants_operator``      arithmetic / comparison / boolean operator swaps
``cargo_mutants_return_value``  whole-function return-value replacement
``cargo_mutants_match_arm``     match-arm / guard deletion or replacement
``cargo_mutants_other``         anything else (e.g. struct-field deletion)
"""

from __future__ import annotations

import json
import random
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from actor_harness.dataset import ToolMissingError
from actor_harness.proc import run_process

from .models import SOURCE_CARGO_MUTANTS, MutantRecord, make_mutant_id

CARGO_MUTANTS_CATEGORIES = (
    "cargo_mutants_operator",
    "cargo_mutants_return_value",
    "cargo_mutants_match_arm",
    "cargo_mutants_other",
)

_GENRE_TO_CATEGORY = {
    "BinaryOperator": "cargo_mutants_operator",
    "UnaryOperator": "cargo_mutants_operator",
    "FnValue": "cargo_mutants_return_value",
    "MatchArm": "cargo_mutants_match_arm",
    "MatchArmGuard": "cargo_mutants_match_arm",
}


class CargoMutantsError(RuntimeError):
    """``cargo mutants`` failed or produced unusable output."""


@dataclass(frozen=True)
class CargoMutant:
    name: str
    file: str
    line: int
    end_line: int
    column: int
    genre: str
    function: str | None
    replacement: str
    diff: str | None

    @property
    def category(self) -> str:
        return _GENRE_TO_CATEGORY.get(self.genre, "cargo_mutants_other")


def parse_mutants_json(text: str) -> list[CargoMutant]:
    """Parse the output of ``cargo mutants --list --json``."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CargoMutantsError(f"cargo-mutants did not emit valid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise CargoMutantsError("expected a JSON array of mutants")
    out: list[CargoMutant] = []
    for item in data:
        span = item.get("span") or {}
        start, end = span.get("start") or {}, span.get("end") or {}
        func = item.get("function")
        out.append(
            CargoMutant(
                name=str(item.get("name", "")),
                file=str(item["file"]).replace("\\", "/"),
                line=int(start.get("line", 0)),
                end_line=int(end.get("line", start.get("line", 0))),
                column=int(start.get("column", 0)),
                genre=str(item.get("genre", "")),
                function=(func.get("function_name") if isinstance(func, dict) else None),
                replacement=str(item.get("replacement", "")),
                diff=item.get("diff"),
            )
        )
    return out


def list_mutants(crate_dir: str | Path, *, timeout: float = 600.0) -> list[CargoMutant]:
    """Run ``cargo mutants --list --json`` inside ``crate_dir``."""
    if shutil.which("cargo") is None:
        raise ToolMissingError("'cargo' not found on PATH")
    res = run_process(
        ["cargo", "mutants", "--list", "--json"],
        cwd=crate_dir, stdin=None, timeout=timeout, inherit_env=True, max_output_bytes=512 * 1024 * 1024,
    )
    if res.timed_out:
        raise CargoMutantsError(f"cargo mutants --list timed out after {timeout:.0f}s")
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", "replace").strip()
        if "no such command" in err or "no such subcommand" in err:
            raise ToolMissingError("cargo-mutants is not installed (cargo install cargo-mutants)")
        raise CargoMutantsError(f"cargo mutants --list failed: {err[-400:]}")
    return parse_mutants_json(res.stdout.decode("utf-8", "replace"))


def stratified_sample(mutants: Sequence[CargoMutant], k: int, seed: int, repo: str) -> list[CargoMutant]:
    """Deterministic sample of ``k`` mutants, round-robin across fault classes."""
    strata: dict[str, list[CargoMutant]] = {}
    for m in sorted(mutants, key=lambda m: (m.file, m.line, m.column, m.name)):
        strata.setdefault(m.category, []).append(m)
    rng = random.Random(f"{seed}|{repo}|cargo_mutants")
    for key in sorted(strata):
        rng.shuffle(strata[key])
    picked: list[CargoMutant] = []
    while len(picked) < k and any(strata.values()):
        for key in sorted(strata):
            if strata[key] and len(picked) < k:
                picked.append(strata[key].pop())
    return picked


def to_record(repo: str, m: CargoMutant) -> MutantRecord | None:
    """Convert to a :class:`MutantRecord`; mutants without a diff are skipped."""
    if not m.diff:
        return None
    return MutantRecord(
        mutant_id=make_mutant_id(repo, SOURCE_CARGO_MUTANTS, m.diff),
        repo_name=repo,
        source=SOURCE_CARGO_MUTANTS,
        fault_category=m.category,
        target_file=m.file,
        line_number=m.line,
        end_line=m.end_line,
        function=m.function,
        rule_id=f"cargo-mutants:{m.genre}",
        description=m.name,
        patch_diff=m.diff if m.diff.endswith("\n") else m.diff + "\n",
    )


def generate(crate_dir: str | Path, repo: str, *, max_mutants: int, seed: int) -> tuple[list[MutantRecord], int]:
    """List, sample and convert. Returns ``(records, n_skipped_without_diff)``."""
    sample = stratified_sample(list_mutants(crate_dir), max_mutants, seed, repo)
    records, skipped = [], 0
    for m in sample:
        rec = to_record(repo, m)
        if rec is None:
            skipped += 1
        else:
            records.append(rec)
    return records, skipped
