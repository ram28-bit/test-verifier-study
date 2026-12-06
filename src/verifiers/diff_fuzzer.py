"""Tier 2 - black-box differential fuzzing of the C reference vs. a Rust mutant.

No existing tests are needed: the C binary *is* the oracle. Inputs are compared
byte for byte (stdout, exit status, optionally stderr and files).

Reproducibility and fairness
----------------------------
The i-th input of a utility is a pure function of ``(seed, i, seed-pool)``.
The identical input stream is therefore replayed against every mutant, and the
C reference's result for each input is computed once and cached. For *cost
accounting* the cached C time is still charged to every check (as a live
harness would pay it), so cost numbers are not flattered by the cache.

One campaign serves every budget
--------------------------------
Because the stream is ordered and a campaign stops at the first counterexample,
a single run yields the outcome at every checkpoint: "caught within N inputs"
is ``catch_index <= N`` and "caught within T seconds" compares cumulative
charged time with ``T``.

Mutation parameters (``configs/...yaml``, ``verifiers.tier2_diff_fuzz``)
    byte_mutation_rate        probability of stacking each *additional* havoc
                              operation on top of the first (geometric depth)
    inject_invalid_utf8_prob  per-input probability of splicing in a raw
                              invalid UTF-8 sequence (0x80..0xFF)
    inject_nul_byte_prob      per-input probability of inserting a NUL byte
"""

from __future__ import annotations

import bisect
import json
import random
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from actor_harness.cli_runner import Executor, OracleConfig, compare_executions
from actor_harness.config import Tier2Config
from actor_harness.llm import LlmClient, LlmError, LlmLedger, PromptTemplate, extract_fenced
from actor_harness.models import CliInvocation, DivergenceDetail, ExecutionResult, InvocationError

from .models import VERIFIER_FUZZ, CheckResult

BOUNDARY_INTS = ["0", "-1", "1", "2", "2147483647", "-2147483648", "4294967295", "007", "+5", "99999999999999999999"]
INVALID_UTF8 = [b"\x80", b"\xff", b"\xfe", b"\xc0\xaf", b"\xe2\x82", b"\xed\xa0\x80", b"\xf8\x88\x80\x80\x80", b"\xc3\x28"]
STDIN_PATTERNS = [
    b"", b"\n", b"a", b"a\n", b"a\nb\n", b"no trailing newline", b"line1\r\nline2\r\n", b"\n\n\n",
    b"\xff\xfe\n", b"\x80\x81\x82\n", b"caf\xc3\xa9\n", b"trunc\xe2\x82", b"a\x00b\n", b"\x00", b"x" * 5000 + b"\n",
]


# --------------------------------------------------------------------------- #
# CLI surface discovery
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class FlagSpec:
    name: str  # includes dashes, e.g. "-n" or "--count"
    takes_arg: bool = False


_HELP_FLAG = re.compile(r"(?<![\w-])(--[A-Za-z][\w-]*|-[A-Za-z0-9])(?=[\s,=\[<]|$)([ =\[]*<?[A-Za-z_]*>?)?")


def parse_help_flags(help_text: str) -> list[FlagSpec]:
    """Heuristically extract flags from ``--help`` output."""
    flags: dict[str, bool] = {}
    for m in _HELP_FLAG.finditer(help_text):
        name, rest = m.group(1), (m.group(2) or "")
        takes = bool(re.match(r"^(=|\s+<)", rest) or re.match(r"^\s+[A-Z]{2,}", rest) or "<" in rest)
        flags[name] = flags.get(name, False) or takes
    return [FlagSpec(n, flags[n]) for n in sorted(flags)]


def parse_getopt(c_source: str) -> list[FlagSpec]:
    """Extract flags from C ``getopt`` / ``getopt_long`` usage."""
    flags: dict[str, bool] = {}
    for m in re.finditer(r"getopt(?:_long(?:_only)?)?\s*\(\s*\w+\s*,\s*[\w\[\]\*\s]+,\s*\"([^\"]*)\"", c_source):
        opts = m.group(1).lstrip("+-:")
        i = 0
        while i < len(opts):
            ch = opts[i]
            takes = i + 1 < len(opts) and opts[i + 1] == ":"
            if ch != ":":
                flags["-" + ch] = takes
            i += 2 if takes else 1
            while i < len(opts) and opts[i] == ":":
                i += 1
    for m in re.finditer(r"\{\s*\"([\w-]+)\"\s*,\s*(no_argument|required_argument|optional_argument|[012])\b", c_source):
        flags["--" + m.group(1)] = m.group(2) in ("required_argument", "optional_argument", "1", "2")
    return [FlagSpec(n, flags[n]) for n in sorted(flags)]


def merge_flags(*groups: Sequence[FlagSpec]) -> list[FlagSpec]:
    merged: dict[str, bool] = {}
    for g in groups:
        for f in g:
            merged[f.name] = merged.get(f.name, False) or f.takes_arg
    return [FlagSpec(n, merged[n]) for n in sorted(merged)]


# --------------------------------------------------------------------------- #
# seeds
# --------------------------------------------------------------------------- #


def builtin_seeds(flags: Sequence[FlagSpec] = (), max_flags: int = 16) -> list[CliInvocation]:
    """Deterministic seed set: empty input, flag combos, boundary ints, raw bytes, long lines."""
    seeds: list[CliInvocation] = []

    def add(desc: str, argv=(), stdin=b"", files=None) -> None:
        seeds.append(CliInvocation.make(argv, stdin, files, description=desc))

    for i, pat in enumerate(STDIN_PATTERNS):
        add(f"stdin pattern {i}", stdin=pat)
    add("empty argument", argv=[""])
    add("dash = stdin", argv=["-"], stdin=b"x\n")
    add("double dash", argv=["--"], stdin=b"x\n")
    add("unknown long flag", argv=["--tlv-no-such-flag"])
    add("unknown short flag", argv=["-%"])
    add("missing file", argv=["tlv_missing.txt"])
    add("directory as file", argv=["."])
    add("binary file", argv=["input.bin"], files={"input.bin": b"\x80\x81\x82\x00\xff\n"})
    add("two files (state reset)", argv=["a.txt", "b.txt"], files={"a.txt": b"1\n2\n3\n", "b.txt": b"x\ny\n"})
    add("two binary files", argv=["a.bin", "b.bin"], files={"a.bin": b"\xff\x00\n\xfe", "b.bin": b"\x80\n"})
    add("same file twice", argv=["a.txt", "a.txt"], files={"a.txt": b"p\nq"})
    add("file then stdin dash", argv=["a.txt", "-"], files={"a.txt": b"l1\nl2\n"}, stdin=b"s1\ns2\n")
    for f in list(flags)[:max_flags]:
        add(f"flag {f.name}", argv=[f.name], stdin=b"a\nb\n")
        add(f"flag {f.name} non-UTF-8 stdin", argv=[f.name], stdin=b"\xff\x80 text\n\x00tail")
        add(f"flag {f.name} repeated", argv=[f.name, f.name], stdin=b"a\n")
        if f.takes_arg:
            for v in BOUNDARY_INTS:
                add(f"flag {f.name} {v}", argv=[f.name, v], stdin=b"a\nb\nc\n")
            add(f"flag {f.name} binary arg", argv=[f.name, b"\xff\xfe"], stdin=b"a\n")
    for a, b in zip(list(flags)[:max_flags], list(flags)[1:max_flags]):
        add(f"flags {a.name} {b.name}", argv=[a.name, b.name], stdin=b"a\n\nb\n")
    return seeds


def load_seed_file(path: str | Path) -> list[CliInvocation]:
    """Load seeds in the fuzz-seed JSON schema (see ``prompts/cli_differential_fuzz_grammar_gen.txt``)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise InvocationError("seed file must contain a JSON array")
    return [CliInvocation.from_dict(d) for d in data]


def parse_seed_response(text: str) -> list[CliInvocation]:
    """Parse an LLM response containing a ```json fenced array of seeds."""
    body = extract_fenced(text, "json")
    data = json.loads(body)
    if not isinstance(data, list):
        raise LlmError("fuzz seed response is not a JSON array")
    seeds = []
    for d in data:
        try:
            seeds.append(CliInvocation.from_dict(d))
        except (InvocationError, TypeError, AttributeError):
            continue  # one malformed seed must not discard the rest
    return seeds


def generate_llm_seeds(
    client: LlmClient,
    template: PromptTemplate,
    *,
    utility: str,
    help_text: str,
    c_main_source: str,
    cache_path: Path,
    ledger: LlmLedger | None = None,
) -> list[CliInvocation]:
    """LLM-synthesised seeds, generated **once per utility** and cached on disk."""
    if cache_path.exists():
        return load_seed_file(cache_path)
    system, user = template.render(utility_name=utility, cli_help_output=help_text, c_main_source=c_main_source)
    resp = client.complete(system, user, max_tokens=6000)
    if ledger:
        ledger.add(utility, "fuzz_grammar", resp)
    seeds = parse_seed_response(resp.text)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps([s.to_dict() for s in seeds], indent=1) + "\n", encoding="utf-8")
    return seeds


# --------------------------------------------------------------------------- #
# byte-level mutation engine
# --------------------------------------------------------------------------- #


def mutate_bytes(data: bytes, rng: random.Random, cfg: Tier2Config, pool: Sequence[bytes] = ()) -> bytes:
    """Havoc / splice / bit-flip / UTF-8-boundary mutation of a byte string."""
    buf = bytearray(data)

    def op_bitflip():
        if buf:
            buf[rng.randrange(len(buf))] ^= 1 << rng.randrange(8)

    def op_replace():
        if buf:
            buf[rng.randrange(len(buf))] = rng.randrange(256)

    def op_insert():
        buf.insert(rng.randrange(len(buf) + 1), rng.randrange(256))

    def op_delete():
        if buf:
            a = rng.randrange(len(buf))
            del buf[a : a + rng.randint(1, 8)]

    def op_truncate():
        if buf:
            del buf[rng.randrange(len(buf)) :]

    def op_duplicate():
        if buf:
            a = rng.randrange(len(buf))
            blk = buf[a : a + rng.randint(1, 16)]
            buf[a:a] = blk * rng.randint(1, 4)

    def op_high_byte():
        if buf:
            buf[rng.randrange(len(buf))] = rng.randrange(0x80, 0x100)

    def op_strip_newline():
        while buf and buf[-1] in (10, 13):
            buf.pop()

    def op_splice():
        if pool:
            other = rng.choice(pool)
            cut = rng.randrange(len(buf) + 1)
            buf[cut:] = other[rng.randrange(len(other) + 1) :]

    def op_boundary_run():
        buf[rng.randrange(len(buf) + 1) : 0] = rng.choice([b"\x00" * 4, b"\xff" * 4, b"\x7f", b"\r", b"\n" * 3])

    ops = [op_bitflip, op_replace, op_insert, op_delete, op_truncate, op_duplicate, op_high_byte,
           op_strip_newline, op_splice, op_boundary_run]
    rng.choice(ops)()
    depth = 1
    while depth < 8 and rng.random() < cfg.byte_mutation_rate:
        rng.choice(ops)()
        depth += 1
    if rng.random() < cfg.inject_invalid_utf8_prob:
        buf[rng.randrange(len(buf) + 1) : 0] = rng.choice(INVALID_UTF8)
    if rng.random() < cfg.inject_nul_byte_prob:
        buf.insert(rng.randrange(len(buf) + 1), 0)
    return bytes(buf)


def _clean_arg(arg: bytes) -> bytes:
    return arg.replace(b"\x00", b"")


class FuzzCorpus:
    """Deterministic, indexable stream of fuzz inputs for one utility."""

    def __init__(self, seeds: Sequence[CliInvocation], cfg: Tier2Config, seed: int | None = None):
        uniq: dict[str, CliInvocation] = {}
        for s in seeds:
            uniq.setdefault(s.fingerprint(), s)
        self.seeds = list(uniq.values())
        if not self.seeds:
            self.seeds = [CliInvocation.make()]
        self.cfg = cfg
        self.seed = cfg.seed if seed is None else seed
        self._stdin_pool = [s.stdin for s in self.seeds if s.stdin]

    def input_at(self, i: int) -> CliInvocation:
        """The ``i``-th input (0-based). Seeds first, verbatim; then mutations."""
        if i < len(self.seeds):
            return self.seeds[i]
        rng = random.Random(f"{self.seed}|{i}")
        base = rng.choice(self.seeds)
        argv = [bytes(a) for a in base.argv]
        stdin = base.stdin
        files = dict(base.files)
        changed = False
        if rng.random() < 0.7:
            stdin = mutate_bytes(stdin, rng, self.cfg, self._stdin_pool)
            changed = True
        if files and rng.random() < 0.4:
            name = rng.choice(sorted(files))
            files[name] = mutate_bytes(files[name], rng, self.cfg, self._stdin_pool)
            changed = True
        if argv and rng.random() < 0.3:
            k = rng.randrange(len(argv))
            mode = rng.random()
            if mode < 0.4:
                argv[k] = rng.choice(BOUNDARY_INTS).encode()
            elif mode < 0.7:
                argv[k] = _clean_arg(mutate_bytes(argv[k], rng, self.cfg))
            elif mode < 0.85:
                argv.insert(k, argv[k])
            else:
                del argv[k]
            changed = True
        if not changed:
            stdin = mutate_bytes(stdin, rng, self.cfg, self._stdin_pool)
        return CliInvocation.make(argv, stdin, files, dict(base.env), description=f"mutant-of:{base.description}")

    def inputs(self, n: int) -> list[CliInvocation]:
        return [self.input_at(i) for i in range(n)]


# --------------------------------------------------------------------------- #
# campaign
# --------------------------------------------------------------------------- #


@dataclass
class FuzzTrace:
    """Raw record of one campaign against one mutant."""

    executed: int = 0
    catch_index: int | None = None  # 1-based index of the first diverging input
    counterexample: CliInvocation | None = None
    divergence: DivergenceDetail | None = None
    stopped_by: str = "budget"  # catch | budget | time
    cum_wall_ms: list[float] = field(default_factory=list)
    cum_user_ms: list[float] = field(default_factory=list)
    cum_sys_ms: list[float] = field(default_factory=list)
    peak_rss_mb: float | None = None

    @property
    def caught(self) -> bool:
        return self.catch_index is not None

    def snapshot(self, i: int) -> tuple[float, float, float]:
        """Cumulative (wall, user, sys) ms after the first ``i`` inputs."""
        if i <= 0:
            return 0.0, 0.0, 0.0
        i = min(i, self.executed)
        return self.cum_wall_ms[i - 1], self.cum_user_ms[i - 1], self.cum_sys_ms[i - 1]


class DiffFuzzer:
    """Runs a campaign of corpus inputs against C reference + Rust candidate."""

    def __init__(self, c_bin: str | Path, corpus: FuzzCorpus, oracle_cfg: OracleConfig, executor: Executor | None = None):
        self.c_bin = Path(c_bin)
        self.corpus = corpus
        self.oracle_cfg = oracle_cfg
        self._own = executor is None
        self.executor = executor or Executor(oracle_cfg)
        self._c_cache: dict[CliInvocation, ExecutionResult] = {}

    def close(self) -> None:
        if self._own:
            self.executor.close()

    def __enter__(self) -> DiffFuzzer:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def c_result(self, inv: CliInvocation) -> ExecutionResult:
        res = self._c_cache.get(inv)
        if res is None:
            res = self.executor.execute(self.c_bin, inv)
            self._c_cache[inv] = res
        return res

    def diverges(self, rust_bin: str | Path, inv: CliInvocation) -> DivergenceDetail | None:
        outcome = compare_executions(self.c_result(inv), self.executor.execute(rust_bin, inv), self.oracle_cfg)
        return None if outcome.equivalent else outcome.primary_divergence

    def run_campaign(self, rust_bin: str | Path, max_inputs: int, max_wall_sec: float) -> FuzzTrace:
        trace = FuzzTrace()
        wall = user = sys_ = 0.0
        for i in range(max_inputs):
            if wall >= max_wall_sec * 1000.0:
                trace.stopped_by = "time"
                break
            inv = self.corpus.input_at(i)
            c = self.c_result(inv)
            r = self.executor.execute(rust_bin, inv)
            # Charge both sides, as a live differential harness would pay.
            wall += c.wall_ms + r.wall_ms
            user += c.cpu_user_ms + r.cpu_user_ms
            sys_ += c.cpu_sys_ms + r.cpu_sys_ms
            for res in (c, r):
                if res.peak_rss_mb is not None:
                    trace.peak_rss_mb = max(trace.peak_rss_mb or 0.0, res.peak_rss_mb)
            trace.executed += 1
            trace.cum_wall_ms.append(wall)
            trace.cum_user_ms.append(user)
            trace.cum_sys_ms.append(sys_)
            outcome = compare_executions(c, r, self.oracle_cfg)
            if not outcome.equivalent:
                trace.catch_index = trace.executed
                trace.counterexample = inv
                trace.divergence = outcome.primary_divergence
                trace.stopped_by = "catch"
                break
        return trace


def derive_checks(trace: FuzzTrace, cfg: Tier2Config) -> list[CheckResult]:
    """Turn one campaign trace into one :class:`CheckResult` per budget checkpoint."""
    results: list[CheckResult] = []

    def make(tier: str, caught: bool, i: int, status: str) -> CheckResult:
        w, u, s = trace.snapshot(i)
        t_catch = trace.snapshot(trace.catch_index)[0] if caught and trace.catch_index else None
        return CheckResult(
            VERIFIER_FUZZ, tier, caught, status, w, u, s, trace.peak_rss_mb,
            inputs_to_catch=trace.catch_index if caught else None,
            inputs_executed=min(i, trace.executed), time_to_catch_ms=t_catch,
            details={"truncated_by_wall_clock": trace.stopped_by == "time"},
        )

    for n in cfg.input_budgets:
        caught = trace.caught and trace.catch_index <= n  # type: ignore[operator]
        i = trace.catch_index if caught else min(n, trace.executed)
        status = "caught" if caught else ("exhausted_time_cap" if trace.stopped_by == "time" and trace.executed < n else "escaped")
        results.append(make(f"inputs:{n}", bool(caught), i or 0, status))
    for t in cfg.time_budgets_sec:
        limit = t * 1000.0
        caught = bool(trace.caught and trace.snapshot(trace.catch_index)[0] <= limit)  # type: ignore[arg-type]
        i = trace.catch_index if caught else bisect.bisect_right(trace.cum_wall_ms, limit)
        status = "caught" if caught else "escaped"
        label = f"{t:g}"
        results.append(make(f"seconds:{label}", caught, i or 0, status))
    return results


# --------------------------------------------------------------------------- #
# counter-example minimisation (for the case-study table)
# --------------------------------------------------------------------------- #


def minimize_counterexample(
    inv: CliInvocation, still_diverges: Callable[[CliInvocation], bool], max_runs: int = 150
) -> CliInvocation:
    """Greedy delta-debugging of ``argv`` elements and ``stdin`` bytes."""
    runs = 0
    best = inv

    def test(candidate: CliInvocation) -> bool:
        nonlocal runs
        if runs >= max_runs:
            return False
        runs += 1
        return still_diverges(candidate)

    def with_(**kw) -> CliInvocation:
        d = dict(argv=best.argv, stdin=best.stdin, files=dict(best.files), env=dict(best.env), description=best.description)
        d.update(kw)
        return CliInvocation.make(**d)

    k = 0
    while k < len(best.argv):  # drop argv elements
        cand = with_(argv=best.argv[:k] + best.argv[k + 1 :])
        if test(cand):
            best = cand
        else:
            k += 1
    chunk = max(1, len(best.stdin) // 2)
    while chunk >= 1 and best.stdin:  # ddmin over stdin
        pos, shrunk = 0, False
        while pos < len(best.stdin):
            cand = with_(stdin=best.stdin[:pos] + best.stdin[pos + chunk :])
            if test(cand):
                best, shrunk = cand, True
            else:
                pos += chunk
        if not shrunk:
            chunk //= 2
        if runs >= max_runs:
            break
    return best
