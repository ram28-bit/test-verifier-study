"""C-to-Rust semantic divergence injector.

Standard mutation operators (``cargo-mutants``) flip ``+`` to ``-`` or replace a
function body with ``Default::default()``. They do *not* model the mistakes an
LLM actually makes when translating C to Rust. This module injects those:

========================================  ====================================
category                                  typical translation bug modelled
========================================  ====================================
``utf8_lossy_coercion``                   raw bytes routed through ``String``
``integer_overflow_or_sign_cast``         wrapping -> saturating, ``u32`` -> ``i32``
``c_string_nul_and_slice_bounds``         NUL terminator / ``..len`` off-by-one
``exit_code_or_error_swallowing``         ``exit(1)`` -> ``exit(0)``, ``unwrap`` -> default
``state_or_flag_reset_omission``          per-file state not reset in a loop
========================================  ====================================

Every rule is a pure function ``SourceView -> Iterator[Candidate]``. Rules are
deliberately *type-preserving* where possible, but a candidate that fails to
compile is simply discarded later by the corpus builder (compile check), so
rules may be aggressive. A mutant that compiles yet is behaviourally
equivalent can still occur (e.g. ``wrapping_add`` that never overflows); the
analysis step reports results both with and without such unconfirmed mutants.

An optional LLM-assisted path (``prompts/c2rust_semantic_fault_injection.txt``)
covers faults that regex rules cannot express.
"""

from __future__ import annotations

import random
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from actor_harness.config import SEMANTIC_CATEGORIES
from actor_harness.llm import LlmClient, LlmLedger, LlmError, PromptTemplate, extract_fenced

from .models import SOURCE_SEMANTIC, MutantRecord, make_mutant_id, unified_diff
from .rust_source import SourceView

CATEGORIES = SEMANTIC_CATEGORIES


@dataclass(frozen=True)
class Candidate:
    """A single textual edit: replace ``text[start:end]`` with ``mutated``."""

    category: str
    rule_id: str
    start: int
    end: int
    original: str
    mutated: str
    description: str


@dataclass(frozen=True)
class FileCandidate:
    file: str  # crate-relative POSIX path
    candidate: Candidate


Rule = Callable[[SourceView], Iterator[Candidate]]


def _cand(view: SourceView, category: str, rule: str, start: int, end: int, mutated: str, desc: str) -> Candidate:
    return Candidate(category, rule, start, end, view.text[start:end], mutated, desc)


# --------------------------------------------------------------------------- #
# utf8_lossy_coercion
# --------------------------------------------------------------------------- #

_LITERAL_ARG = re.compile(r"\s*(?:&\s*)?(?:\[\s*)?b[\"']")


def _utf8_write_all(view: SourceView) -> Iterator[Candidate]:
    for _, o, c in view.calls("write_all", method=True):
        arg = view.text[o + 1 : c]
        if not arg.strip() or "from_utf8_lossy" in arg or _LITERAL_ARG.match(arg):
            continue
        yield _cand(
            view, "utf8_lossy_coercion", "utf8.write_all_lossy", o + 1, c,
            f"String::from_utf8_lossy({arg.strip()}).as_bytes()",
            "route written bytes through String::from_utf8_lossy",
        )


def _utf8_fs_read(view: SourceView) -> Iterator[Candidate]:
    for m in re.finditer(r"(?<![\w.])(?:std::)?fs::read\s*\(", view.masked):
        close = view.match_paren(m.end() - 1)
        if close is None:
            continue
        arg = view.text[m.end() : close]
        yield _cand(
            view, "utf8_lossy_coercion", "utf8.fs_read_via_string", m.start(), close + 1,
            f"std::fs::read_to_string({arg}).map(|__tlv_s| __tlv_s.into_bytes())",
            "read file as UTF-8 String instead of raw bytes",
        )


_READ_TO_END = re.compile(
    r"((?:[A-Za-z_]\w*::)*[A-Za-z_]\w*(?:\(\))?(?:\.lock\(\))?)\.read_to_end\(\s*&mut\s+([A-Za-z_]\w*)\s*\)"
)


def _utf8_read_to_end(view: SourceView) -> Iterator[Candidate]:
    for m in _READ_TO_END.finditer(view.masked):
        recv, buf = m.group(1), m.group(2)
        mutated = (
            "({ let mut __tlv_s = String::new(); "
            f"let __tlv_r = {recv}.read_to_string(&mut __tlv_s); "
            f"{buf}.extend_from_slice(__tlv_s.as_bytes()); __tlv_r }})"
        )
        yield _cand(view, "utf8_lossy_coercion", "utf8.read_to_end_via_string", m.start(), m.end(), mutated,
                    "read input through read_to_string instead of read_to_end")


# --------------------------------------------------------------------------- #
# integer_overflow_or_sign_cast
# --------------------------------------------------------------------------- #

_SIGN_FLIP = {
    "u8": "i8", "u16": "i16", "u32": "i32", "u64": "i64", "u128": "i128", "usize": "isize",
    "i8": "u8", "i16": "u16", "i32": "u32", "i64": "u64", "i128": "u128", "isize": "usize",
}


def _int_wrapping(view: SourceView) -> Iterator[Candidate]:
    for m in re.finditer(r"\.\s*(wrapping_(?:add|sub|mul))\s*\(", view.masked):
        name = m.group(1)
        yield _cand(view, "integer_overflow_or_sign_cast", "int.wrapping_to_saturating", m.start(1), m.end(1),
                    name.replace("wrapping_", "saturating_"), f"replace {name} with saturating variant")


def _int_cast(view: SourceView) -> Iterator[Candidate]:
    for m in re.finditer(r"\bas\s+(u8|u16|u32|u64|u128|usize|i8|i16|i32|i64|i128|isize)\b", view.masked):
        ty = m.group(1)
        yield _cand(view, "integer_overflow_or_sign_cast", "int.cast_signedness_flip", m.start(1), m.end(1),
                    _SIGN_FLIP[ty], f"flip cast signedness `as {ty}` -> `as {_SIGN_FLIP[ty]}`")


def _int_mask(view: SourceView) -> Iterator[Candidate]:
    for m in re.finditer(r"\b0[xX](f{2}|f{4}|f{8})(?![0-9a-fA-F_])", view.masked, re.IGNORECASE):
        digits = m.group(1)
        new = "7" + (("F" if digits.isupper() else "f") * (len(digits) - 1))
        yield _cand(view, "integer_overflow_or_sign_cast", "int.mask_narrowing", m.start(1), m.end(1), new,
                    f"narrow bit mask 0x{digits} -> 0x{new}")


# --------------------------------------------------------------------------- #
# c_string_nul_and_slice_bounds
# --------------------------------------------------------------------------- #

_SLICE_END = re.compile(r"\[([^\[\]\n;]*?)\.\.(=?)\s*([A-Za-z_]\w*(?:\.\w+)*(?:\(\))?)\s*\]")


def _nul_slice_end(view: SourceView) -> Iterator[Candidate]:
    for m in _SLICE_END.finditer(view.masked):
        inclusive, end_expr = m.group(2), m.group(3)
        if inclusive:
            yield _cand(view, "c_string_nul_and_slice_bounds", "nul.slice_end_minus_one", m.start(2), m.end(2), "",
                        f"make inclusive range exclusive (drops last element) `..={end_expr}`")
        else:
            yield _cand(view, "c_string_nul_and_slice_bounds", "nul.slice_end_minus_one", m.start(3), m.end(3),
                        f"{view.text[m.start(3):m.end(3)]}.saturating_sub(1)",
                        f"shift slice end `..{end_expr}` by one")


_NUL_COMPARE = re.compile(r"==\s*(?:0u8\b|0x00\b|0\b|b'\\(?:0|x00)')|\b0\s*==")


def _nul_position(view: SourceView) -> Iterator[Candidate]:
    for _, o, c in view.calls("position", method=True):
        if _NUL_COMPARE.search(view.text[o + 1 : c]):
            yield Candidate("c_string_nul_and_slice_bounds", "nul.position_off_by_one", c + 1, c + 1, "",
                            ".map(|__tlv_p| __tlv_p + 1)", "NUL search returns index one past the terminator")


_PUSH_STMT = re.compile(
    r"^([ \t]*)([A-Za-z_]\w*(?:\.\w+)*)\.push\(\s*([^()]*?)\s*\)\s*;[ \t]*(?:\n|\Z)", re.MULTILINE
)
_NUL_VALUES = {"0", "0u8", "b'\\0'", "b'\\x00'"}


def _nul_terminator_push(view: SourceView) -> Iterator[Candidate]:
    for m in _PUSH_STMT.finditer(view.masked):
        if view.text[m.start(3) : m.end(3)].strip() in _NUL_VALUES:
            yield _cand(view, "c_string_nul_and_slice_bounds", "nul.terminator_push_dropped", m.start(), m.end(), "",
                        "drop the push of the C NUL terminator")


# --------------------------------------------------------------------------- #
# exit_code_or_error_swallowing
# --------------------------------------------------------------------------- #


def _exit_call(view: SourceView) -> Iterator[Candidate]:
    for s, o, c in view.calls(r"(?:std::)?(?:process::)?exit", method=False):
        if re.search(r"\bfn\s*$", view.masked[:s]):
            continue  # function definition, not a call
        arg = view.text[o + 1 : c].strip()
        if arg in {"0", "0i32", ""}:
            continue
        yield _cand(view, "exit_code_or_error_swallowing", "exit.nonzero_to_zero", o + 1, c, "0",
                    f"exit({arg}) -> exit(0)")


def _exit_code(view: SourceView) -> Iterator[Candidate]:
    for m in re.finditer(r"\bExitCode::FAILURE\b", view.masked):
        yield _cand(view, "exit_code_or_error_swallowing", "exit.failure_to_success", m.start(), m.end(),
                    "ExitCode::SUCCESS", "ExitCode::FAILURE -> ExitCode::SUCCESS")
    for m in re.finditer(r"\bExitCode::from\s*\(\s*([1-9]\d*)(?:u8)?\s*\)", view.masked):
        yield _cand(view, "exit_code_or_error_swallowing", "exit.code_from_nonzero_to_zero", m.start(1), m.end(1), "0",
                    f"ExitCode::from({m.group(1)}) -> ExitCode::from(0)")


def _err_unwrap(view: SourceView) -> Iterator[Candidate]:
    for s, o, c in view.calls("unwrap", method=True):
        if not view.text[o + 1 : c].strip():
            yield _cand(view, "exit_code_or_error_swallowing", "err.unwrap_to_default", s, c + 1,
                        ".unwrap_or_default()", "swallow error: unwrap() -> unwrap_or_default()")
    for s, o, c in view.calls("expect", method=True):
        yield _cand(view, "exit_code_or_error_swallowing", "err.expect_to_default", s, c + 1,
                    ".unwrap_or_default()", "swallow error: expect(..) -> unwrap_or_default()")


# --------------------------------------------------------------------------- #
# state_or_flag_reset_omission
# --------------------------------------------------------------------------- #

_VALUE = (
    r"(?:0(?:u\d+|usize|i\d+|isize)?|false|true|None|Vec::new\(\)|String::new\(\)|"
    r"(?:HashMap|HashSet|BTreeMap|BTreeSet|VecDeque)::new\(\)|Default::default\(\)|\d+(?:\.\d+)?)"
)
_RESET_ASSIGN = re.compile(
    r"^([ \t]*)([A-Za-z_]\w*(?:\.\w+)*)[ \t]*=[ \t]*" + _VALUE + r"[ \t]*;[ \t]*(?:\n|\Z)", re.MULTILINE
)
_RESET_CLEAR = re.compile(r"^([ \t]*)([A-Za-z_]\w*(?:\.\w+)*)\.clear\(\)[ \t]*;[ \t]*(?:\n|\Z)", re.MULTILINE)


def _state_reset(view: SourceView) -> Iterator[Candidate]:
    for rx, kind in ((_RESET_ASSIGN, "assignment"), (_RESET_CLEAR, "clear()")):
        for m in rx.finditer(view.masked):
            loop = view.innermost_loop(m.start())
            if loop is None:
                continue
            root = m.group(2).split(".")[0]
            declared_inside = re.search(rf"\blet\s+(?:mut\s+)?{re.escape(root)}\b", view.masked[loop[0] : m.start()])
            if declared_inside:
                continue  # loop-local variable: removing the reset is not a stale-state bug
            yield _cand(view, "state_or_flag_reset_omission", "state.reset_omitted", m.start(), m.end(), "",
                        f"omit per-iteration reset ({kind}) of `{m.group(2)}`")


# --------------------------------------------------------------------------- #
# rule registry and scanning
# --------------------------------------------------------------------------- #

RULES: dict[str, list[tuple[str, Rule]]] = {
    "utf8_lossy_coercion": [
        ("utf8.write_all_lossy", _utf8_write_all),
        ("utf8.fs_read_via_string", _utf8_fs_read),
        ("utf8.read_to_end_via_string", _utf8_read_to_end),
    ],
    "integer_overflow_or_sign_cast": [
        ("int.wrapping_to_saturating", _int_wrapping),
        ("int.cast_signedness_flip", _int_cast),
        ("int.mask_narrowing", _int_mask),
    ],
    "c_string_nul_and_slice_bounds": [
        ("nul.slice_end_minus_one", _nul_slice_end),
        ("nul.position_off_by_one", _nul_position),
        ("nul.terminator_push_dropped", _nul_terminator_push),
    ],
    "exit_code_or_error_swallowing": [
        ("exit.nonzero_to_zero", _exit_call),
        ("exit.failure_to_success", _exit_code),
        ("err.unwrap_to_default", _err_unwrap),
    ],
    "state_or_flag_reset_omission": [
        ("state.reset_omitted", _state_reset),
    ],
}


def _valid(view: SourceView, cand: Candidate) -> bool:
    if cand.mutated == cand.original:
        return False
    probe = cand.start if cand.end > cand.start else cand.start - 1
    if probe < 0 or probe >= len(view.text) or not view.is_code[probe]:
        return False
    return not view.in_test_code(cand.start)


def find_candidates(source: str, categories: Sequence[str] | None = None) -> list[Candidate]:
    """All edit candidates in ``source``, in a deterministic order."""
    view = SourceView(source)
    seen: set[tuple[int, int, str]] = set()
    out: list[Candidate] = []
    for category in categories or CATEGORIES:
        for _, rule in RULES[category]:
            for cand in rule(view):
                key = (cand.start, cand.end, cand.mutated)
                if key in seen or not _valid(view, cand):
                    continue
                seen.add(key)
                out.append(cand)
    out.sort(key=lambda c: (c.start, c.end, c.rule_id))
    return out


def apply_candidate(source: str, cand: Candidate) -> str:
    return source[: cand.start] + cand.mutated + source[cand.end :]


def sample_candidates(
    cands: Sequence[FileCandidate], k: int, rng: random.Random
) -> list[FileCandidate]:
    """Pick ``k`` candidates, round-robin across rules for diversity (deterministic)."""
    by_rule: dict[str, list[FileCandidate]] = {}
    for fc in sorted(cands, key=lambda f: (f.file, f.candidate.start, f.candidate.rule_id)):
        by_rule.setdefault(fc.candidate.rule_id, []).append(fc)
    for rule in sorted(by_rule):
        rng.shuffle(by_rule[rule])
    picked: list[FileCandidate] = []
    while len(picked) < k and any(by_rule.values()):
        for rule in sorted(by_rule):
            if by_rule[rule] and len(picked) < k:
                picked.append(by_rule[rule].pop())
    return picked


# --------------------------------------------------------------------------- #
# crate-level generation
# --------------------------------------------------------------------------- #


def rust_source_files(crate_dir: Path) -> list[Path]:
    src = crate_dir / "src"
    return sorted(p for p in src.rglob("*.rs")) if src.is_dir() else []


class SemanticMutator:
    """Generate labelled semantic-fault records for one crate."""

    def __init__(
        self,
        seed: int = 42,
        per_category: int = 5,
        categories: Sequence[str] | None = None,
        llm: LlmClient | None = None,
        llm_prompt_path: str | Path | None = None,
        llm_per_category: int = 0,
        ledger: LlmLedger | None = None,
    ):
        self.seed = seed
        self.per_category = per_category
        self.categories = list(categories or CATEGORIES)
        self.llm = llm
        self.llm_prompt_path = llm_prompt_path
        self.llm_per_category = llm_per_category
        self.ledger = ledger

    def candidates(self, crate_dir: Path) -> list[FileCandidate]:
        found: list[FileCandidate] = []
        for path in rust_source_files(crate_dir):
            rel = path.relative_to(crate_dir).as_posix()
            text = path.read_text(encoding="utf-8")
            found.extend(FileCandidate(rel, c) for c in find_candidates(text, self.categories))
        return found

    def generate(self, crate_dir: str | Path, repo_name: str, c_src_dir: str | Path | None = None) -> list[MutantRecord]:
        crate_dir = Path(crate_dir)
        all_cands = self.candidates(crate_dir)
        texts: dict[str, str] = {}
        records: list[MutantRecord] = []
        for category in self.categories:
            pool = [fc for fc in all_cands if fc.candidate.category == category]
            rng = random.Random(f"{self.seed}|{repo_name}|{category}")
            for fc in sample_candidates(pool, self.per_category, rng):
                text = texts.setdefault(fc.file, (crate_dir / fc.file).read_text(encoding="utf-8"))
                records.append(self._record(repo_name, fc.file, text, apply_candidate(text, fc.candidate), fc.candidate))
            if self.llm and self.llm_per_category > 0:
                records.extend(self._llm_records(crate_dir, repo_name, category, c_src_dir, rng))
        return _dedupe(records)

    @staticmethod
    def _record(repo: str, rel: str, old: str, new: str, cand: Candidate) -> MutantRecord:
        view = SourceView(old)
        patch = unified_diff(rel, old, new)
        line, _ = view.line_col(cand.start)
        end_line, _ = view.line_col(max(cand.end - 1, cand.start))
        return MutantRecord(
            mutant_id=make_mutant_id(repo, SOURCE_SEMANTIC, patch),
            repo_name=repo,
            source=SOURCE_SEMANTIC,
            fault_category=cand.category,
            target_file=rel,
            line_number=line,
            end_line=end_line,
            function=view.enclosing_fn(cand.start),
            rule_id=cand.rule_id,
            description=cand.description,
            patch_diff=patch,
        )

    # -- optional LLM-assisted path ---------------------------------------- #

    def _llm_records(self, crate_dir: Path, repo: str, category: str, c_src_dir, rng: random.Random) -> list[MutantRecord]:
        assert self.llm is not None
        if not self.llm_prompt_path:
            raise LlmError("llm_prompt_path is required for LLM-assisted injection")
        template = PromptTemplate.load(self.llm_prompt_path)
        # Prefer functions where a rule already found a hook for this category.
        hooks: list[tuple[str, str]] = []
        for fc in self.candidates(crate_dir):
            if fc.candidate.category != category:
                continue
            text = (crate_dir / fc.file).read_text(encoding="utf-8")
            name = SourceView(text).enclosing_fn(fc.candidate.start)
            if name and (fc.file, name) not in hooks:
                hooks.append((fc.file, name))
        rng.shuffle(hooks)
        out: list[MutantRecord] = []
        for rel, name in hooks[: self.llm_per_category]:
            old = (crate_dir / rel).read_text(encoding="utf-8")
            rec = self.inject_with_llm(template, repo, rel, old, name, category, c_function_source(c_src_dir, name))
            if rec:
                out.append(rec)
        return out

    def inject_with_llm(
        self, template: PromptTemplate, repo: str, rel: str, old: str, fn_name: str, category: str, c_source: str
    ) -> MutantRecord | None:
        assert self.llm is not None
        view = SourceView(old)
        span = next((f for f in view.functions if f.name == fn_name), None)
        if span is None:
            return None
        start = old.rfind("\n", 0, re.search(rf"\bfn\s+{re.escape(fn_name)}\b", view.masked).start()) + 1  # type: ignore[union-attr]
        original_fn = old[start : span.body_end + 1]
        if old.count(original_fn) != 1:
            return None
        system, user = template.render(
            fault_category=category, reference_c_source=c_source, target_rust_function=original_fn
        )
        resp = self.llm.complete(system, user)
        if self.ledger:
            self.ledger.add(repo, "fault_injection", resp)
        try:
            mutated_fn = extract_fenced(resp.text, "rust").rstrip("\n")
        except LlmError:
            return None
        if mutated_fn.strip() == original_fn.strip():
            return None
        new = old.replace(original_fn, mutated_fn, 1)
        patch = unified_diff(rel, old, new)
        line = view.line_col(start)[0]
        return MutantRecord(
            mutant_id=make_mutant_id(repo, SOURCE_SEMANTIC, patch),
            repo_name=repo,
            source=SOURCE_SEMANTIC,
            fault_category=category,
            target_file=rel,
            line_number=line,
            end_line=view.line_col(span.body_end)[0],
            function=fn_name,
            rule_id=f"llm:{category}",
            description="LLM-injected semantic fault",
            patch_diff=patch,
        )


def c_function_source(c_src_dir: str | Path | None, name: str, max_chars: int = 6000) -> str:
    """Best-effort extraction of a C function definition by name."""
    if c_src_dir is None:
        return "/* reference C source unavailable */"
    pattern = re.compile(rf"^[A-Za-z_][\w\s\*]*\b{re.escape(name)}\s*\([^;{{}}]*\)\s*\{{", re.MULTILINE)
    for path in sorted(Path(c_src_dir).rglob("*.c")):
        text = path.read_text(encoding="utf-8", errors="replace")
        m = pattern.search(text)
        if not m:
            continue
        depth, i = 0, m.end() - 1
        while i < len(text):
            depth += (text[i] == "{") - (text[i] == "}")
            i += 1
            if depth == 0:
                break
        return text[m.start() : i][:max_chars]
    return "/* no C function with this name was found; use the whole program as context */"


def _dedupe(records: list[MutantRecord]) -> list[MutantRecord]:
    seen: set[str] = set()
    out = []
    for r in records:
        if r.mutant_id not in seen:
            seen.add(r.mutant_id)
            out.append(r)
    return out
