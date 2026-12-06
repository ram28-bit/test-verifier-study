# Build Prompt 03: Multi-Tier Verification Ladder (Existing Tests, Diff Fuzzing, Symbolic Checking)

## Objective
Implement the three verification tiers (`src/verifiers/`) and run every materialized semantic mutant from Prompt 02 through all tiers to measure **which checks catch which faults** and **how often existing tests lie**.

## Requirements

1. **Tier 1 — Existing Project Test Suite (`src/verifiers/existing_tests.py`)**:
   - Apply the mutant patch to an isolated workspace copy, rebuild, and run the utility's existing test suite (`cargo test` + ACToR's pre-existing CLI test cases).
   - Record `caught: bool`. Any mutant where `caught == False` is a **Silent Test Escape** ("tests lied").

2. **Tier 2 — Black-Box CLI Differential Fuzzing (`src/verifiers/diff_fuzzer.py`)**:
   - Implement a fast, byte-aware black-box differential fuzzer comparing the reference C binary (`bin_c`) against the mutated Rust binary (`bin_rust_mutant`) without needing any pre-existing tests (following *Flourine*'s I/O equivalence approach):
     - **Seed Generation:** Combine empty inputs, CLI flag combinations parsed from `--help` / C `getopt` calls, boundary integers (`0`, `-1`, `INT_MAX`, `INT_MIN`), long lines (`>4096` bytes), and LLM-synthesized CLI edge-case grammars (`prompts/cli_differential_fuzz_grammar_gen.txt`, cached once per utility).
     - **Byte-Level Mutation Engine:** Apply havoc/splice/bit-flip/UTF-8-boundary mutations (injecting raw `0x80..0xFF` invalid UTF-8 sequences, embedded `\0` NUL bytes, missing trailing newlines, and random byte truncations).
     - **Multi-Budget Evaluation:** Evaluate each mutant at progressive fuzzing budgets (`N = 50`, `250`, `1,000`, `5,000` inputs or wall-clock caps `0.5s`, `2s`, `10s`, `30s`) so we can plot exact **Detection Rate vs. Check Cost** curves.
     - Stop early as soon as a counterexample (`c_stdout != rust_stdout` or `c_exit != rust_exit`) is found, recording `inputs_executed_until_catch` and `time_to_catch_ms`.

3. **Tier 3 — Bounded Symbolic Checking with Kani (`src/verifiers/symbolic_kani.py`)**:
   - Implement an optional deep-verification tier using **Kani** (`cargo kani`) for utilities with extractable pure/core functions:
     - Generate or load bounded `#[kani::proof]` equivalence harnesses (`prompts/kani_symbolic_harness_gen.txt`) that construct symbolic byte arrays/integers (`kani::any()`) up to bound `B` (e.g., `B = 16` bytes) and assert equivalence between reference specification logic and the Rust implementation.
     - Run `cargo kani --default-unwind <B>` with a strict timeout (e.g., `60s`), recording `caught: bool` (verification failure / assertion violation), `kani_status` (`SUCCESS`, `FAILURE`, `TIMEOUT`, `UNSUPPORTED`), and wall-clock time.

4. **Unified Runner (`src/verifiers/run_ladder_eval.py`)**:
   - Run all mutants across Tier 1, Tier 2 (all budget checkpoints), and Tier 3 (on supported utilities), saving per-mutant outcomes to `runs/{run_id}/mutant_results.jsonl`.
