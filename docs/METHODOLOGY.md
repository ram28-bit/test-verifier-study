# Methodology

## Research questions

1. **RQ1: How often do tests lie?** What fraction of known semantic faults, injected into
   Rust translations that pass 100% of their existing tests, are *not* caught by those tests?
2. **RQ2: Which fault classes escape most?** Do C-to-Rust-specific faults (UTF-8 coercion,
   NUL handling, exit-code swallowing, stale state) escape more than generic mutation
   operators?
3. **RQ3: What does extra verification buy, and at what price?** Marginal recall on
   test-escaping faults versus wall-clock and dollar cost, for differential fuzzing at several
   budgets and for bounded symbolic checking.
4. **RQ4: What is the best ordering?** Which ladder of checks minimises expected cost for a
   target recall?

## Definitions

| Term | Definition |
|---|---|
| *Baseline translation* | A (C, Rust) pair where the Rust crate builds, passes `cargo test`, passes every existing CLI case against its expected output, **and** is byte-identical to the C binary on every existing CLI case. |
| *Mutant* | A baseline translation with one injected fault (a patch) that still compiles and touches executed code. |
| *Caught* | A check reported a failure on the mutant. |
| *Silent test escape* | A mutant that Tier 1 did **not** catch. |
| *Test-lying rate* | silent escapes / all mutants, with a 95% Wilson interval. |
| *Confirmed escape* | An escape that at least one other check caught. Proof that the fault is observable, so it is **not** an equivalent mutant. |
| *Confirmed lying rate* | confirmed escapes / (caught by tests + confirmed escapes). A conservative figure: mutants no check can distinguish are dropped from the denominator instead of being counted against the tests. |
| *Detectable mutant* | Caught by at least one candidate check. The recall denominator used by the ladder optimizer. |

Report **both** the raw and the confirmed lying rate. The raw rate is an upper bound inflated
by equivalent mutants; the confirmed rate is a lower-bound-style estimate that assumes
undetected mutants are equivalent.

## Fault classes

**`cargo-mutants`** (generic operators), classified by the tool's "genre":
`cargo_mutants_operator` (arithmetic/comparison/boolean operator swaps),
`cargo_mutants_return_value` (function body replaced by a default value),
`cargo_mutants_match_arm`, `cargo_mutants_other`.

**Semantic C-to-Rust injector** (this study's contribution), five categories, each with
type-preserving rules (a candidate that fails to compile is discarded):

| Category | Rules | Modelled translation bug |
|---|---|---|
| `utf8_lossy_coercion` | `write_all(x)` via `String::from_utf8_lossy`; `fs::read` via `read_to_string`; `read_to_end` via `read_to_string` | raw bytes routed through UTF-8 `String` |
| `integer_overflow_or_sign_cast` | `wrapping_*` to `saturating_*`; signedness-flipped `as` casts; narrowed bit masks (`0xFF` to `0x7F`) | C modular arithmetic / implicit conversions |
| `c_string_nul_and_slice_bounds` | slice end shifted by one; NUL search returns index+1; NUL terminator `push` dropped | C string / buffer length conventions |
| `exit_code_or_error_swallowing` | `exit(n)` to `exit(0)`; `ExitCode::FAILURE` to `SUCCESS`; `unwrap`/`expect` to `unwrap_or_default` | error status not propagated |
| `state_or_flag_reset_omission` | per-iteration reset (`x = 0;`, `v.clear();`) removed inside a loop, for variables declared outside it | stale per-file state across a loop |

An optional LLM-assisted path (`--llm-per-category`) uses
`prompts/c2rust_semantic_fault_injection.txt` to produce faults the regex rules cannot express.

## Verification tiers

**Tier 1, existing tests.** `cargo test --release`, then every existing CLI case compared with the
*project's expected output* (never with C). A timeout counts as caught.

**Tier 2, differential fuzzing.** The C binary is the oracle. Seeds: built-in edge cases (empty
input, invalid UTF-8, embedded NUL, very long lines, boundary integers, missing files, directories,
multi-file state, flags discovered from `--help` and C `getopt`) plus optional LLM-generated seeds
(once per utility, cached). A byte-level engine then mutates `stdin`, file contents and `argv`
(bit flips, replacement, insertion, deletion, truncation, duplication, high-byte injection, splicing,
invalid-UTF-8 and NUL injection). Parameters: `byte_mutation_rate` is the probability of stacking each
*additional* havoc operation (geometric depth, capped at 8); `inject_invalid_utf8_prob` and
`inject_nul_byte_prob` are per-input injection probabilities.

**Tier 3, Kani.** A `#[cfg(kani)]` harness asserts equivalence with a reference specification over
symbolic inputs. Outcome handling is deliberately conservative:

| Kani result | Treated as |
|---|---|
| verification successful | not caught |
| genuine failure (assertion / panic / overflow) | **caught** |
| failure caused only by insufficient unwinding | *not* caught (reported as `UNWIND`) |
| solver timeout | not caught |
| Kani missing, no harness, or harness does not cover the mutated function | **not applicable** (`caught = null`, excluded from recall) |
| harness fails on the *unmutated* baseline | not applicable (`INVALID_HARNESS`) |

## Fairness and measurement decisions

- **One input stream per utility**, identical for every mutant: the *i*-th input is a pure function
  of `(seed, i, seed pool)`.
- **One campaign serves all budgets.** The stream is ordered and a campaign stops at the first
  counterexample, so "caught within *N* inputs" is `catch_index <= N` and "caught within *T* seconds"
  compares cumulative time with *T*. Recall is therefore monotone in the budget by construction.
- **Cached C results are still charged.** The C reference is executed once per input and cached, but
  its measured time is added to every check's cost, as a live harness would pay.
- **Build cost is reported separately** (`build_ms` per mutant); a candidate must build in any
  pipeline, so it is not part of a check's marginal cost. The test-profile compile inside
  `cargo test` *is* part of Tier 1's cost.
- **Resource metering** uses `os.wait4` per child (exact CPU time and peak RSS), a minimal
  deterministic environment (`LC_ALL=C`, `TZ=UTC`), a canonical `argv[0]`, and one work-directory
  path shared by both binaries so path-dependent output cannot create false divergences.
- **Comparison never decodes text.** `stdout` and (in strict mode) `stderr` are compared as raw bytes;
  exit status and a SHA-256 digest of every file left in the work directory are also compared.
  If both programs time out the result is *inconclusive*, not a divergence.

## Cost model

```
cpu_usd          = max(wall_s, cpu_user_s + cpu_sys_s) * cpu_core_usd_per_sec
amortized_llm    = one-time LLM token cost per utility / number of mutants checked on it
total_check_usd  = cpu_usd + amortized_llm_usd
```

A worker core is occupied for the wall-clock duration of a check; a multi-threaded check is charged for the
CPU it actually used. The budget tiers of one fuzz campaign are *alternative* ladder choices, not additive
checks, so each tier row carries the full per-mutant LLM share.

## Ladder optimisation

A ladder is an ordered list of stages; a mutant stops at the first stage that catches it. Stages of one
verifier family are alternative budgets, so a ladder uses at most one stage per family.

The study design's closed form is `E[Cost] = c1 + (1-p1) c2 + (1-p1)(1-p2) c3 + ...`. The policy is computed
instead by **replaying the measured per-mutant outcomes and costs** down every admissible ladder, which needs no
independence assumption and is exact for the evaluated corpus. The two agree whenever stage costs are
constant (checked in `tests/test_analysis.py`).

The Pareto front minimises expected dollars and maximises recall on *detectable* mutants. The recommended
ladder is the cheapest front member reaching `ladder_optimizer.target_recall`; if none does, the
highest-recall one (and the file says so). Each stage reports its conditional catch probability, expected
marginal dollars and milliseconds, and marginal recall per millisecond.

## Threats to validity

1. **Equivalent mutants.** Some injected faults compile but do not change observable behaviour (e.g. a
   `wrapping_add` that never overflows). Mitigation: the confirmed lying rate and the detectable-mutant
   recall denominator. Residual risk: a real fault that *no* tier can distinguish is treated as equivalent.
2. **Synthetic, compile-filtered faults.** Rules are type-preserving or compile-checked, which biases the
   corpus toward faults expressible as small local edits. Faults that need larger rewrites are
   under-represented. The LLM path partially addresses this.
3. **Representativeness of the five categories.** They are taken from known translation failure modes, not
   mined from a corpus of real LLM translation bugs.
4. **Coverage filter.** Mutants are restricted to lines executed by the baseline tests, which makes Tier 1
   *more* favourable than reality (tests cannot miss code they never run). If coverage tooling is
   unavailable the filter is skipped and `covered` is recorded as `null`.
5. **Fuzzing dependence on seeds and budget.** Recall is a function of the seed pool and budgets; the
   curves, not a single number, are the result.
6. **Oracle strictness.** By default `stderr` is compared by exit class only
   (`require_byte_identical_stderr: false`). Enabling strict mode will raise detection, and also raise the
   baseline rejection rate for messages that differ cosmetically.
7. **Kani coverage.** Tier 3 only judges mutants inside functions a validated harness covers; its recall is
   reported over *applicable* checks, with the not-applicable count alongside.
8. **Timing noise.** Wall-clock cost depends on hardware and load. Use `--jobs 1`, a quiet machine, and
   report hardware. Dollar figures are a linear function of the configured price.
9. **Dataset layout assumption.** The loader assumes the layout in `DATA_FORMAT.md`; adapting it to
   another layout must not change the oracle or the baseline criteria.
10. **Toolchain drift.** `cargo-mutants`, Rust and Kani versions change generated mutants and results.
    Versions are recorded in the manifest and in `run_meta.json`.
