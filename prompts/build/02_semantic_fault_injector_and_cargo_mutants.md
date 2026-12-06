# Build Prompt 02: Controlled Semantic Fault Injector (`cargo-mutants` + C-to-Rust Divergence Mutators)

## Objective
Build the controlled fault-injection engine (`src/fault_injection/`) that takes test-passing Rust crates from Prompt 01 and generates a labeled corpus of **semantic faults**—combining standard AST mutations (`cargo-mutants`) with domain-specific **C-to-Rust translation hallucination mutators**.

## Requirements

1. **`cargo-mutants` Orchestrator (`src/fault_injection/cargo_mutants_runner.py`)**:
   - Invoke `cargo mutants --list --json` on each test-passing Rust crate in `data/verified_baseline_manifest.json`.
   - Extract candidate mutations (arithmetic operator swaps, boundary condition `<` vs `<=`, boolean negation, return value replacement, match arm deletion).
   - Sample a deterministic, stratified subset of mutants per utility (configurable via `max_cargo_mutants_per_repo`, e.g., 25–50 per utility) so runtime scales cleanly across all 63 utilities.

2. **C-to-Rust Semantic Divergence Injector (`src/fault_injection/semantic_mutator.py`)**:
   - Implement AST/regex-guided and optional LLM-assisted (`prompts/c2rust_semantic_fault_injection.txt`) fault injectors targeting real LLM translation bugs that standard mutation operators miss:
     - **`utf8_lossy_coercion` (RustAssure-style):** Replace raw byte I/O (`io::Read` / `Vec<u8>` / `b"..."` / `OsStr`) with UTF-8 string conversion (`String::from_utf8_lossy`, `BufRead::read_line`, `.to_str().unwrap()`), causing silent corruption on arbitrary binary or non-UTF-8 inputs.
     - **`integer_overflow_or_sign_cast`:** Replace wrapping/checked C-style arithmetic (`wrapping_add`, `u32` casts) with saturating arithmetic, panicking debug/release casts, or signed/unsigned comparison flips (`i32` vs `u32`).
     - **`c_string_nul_and_slice_bounds`:** Drop C `\0` null-terminator handling when parsing buffers or shift slice end-indices by 1 (`..len - 1` vs `..len`).
     - **`exit_code_or_error_swallowing`:** Replace non-zero `std::process::exit(code)` or error propagation with `exit(0)` or `unwrap_or_default()`.
     - **`state_or_flag_reset_omission`:** Omit loop-state reinitialization across multiple CLI file arguments (a classic stateful C loop translation bug).

3. **Mutant Materialization & Non-Triviality Filter (`src/fault_injection/corpus_builder.py`)**:
   - Materialize each mutant as a reproducible unified `.patch` file under `data/mutants/{repo_name}/{mutant_id}.patch` with metadata (`mutant_id`, `repo_name`, `source` in `{"cargo_mutants", "semantic_injector"}`, `fault_category`, `target_file`, `line_number`, `patch_diff`).
   - Verify that every materialized mutant still compiles cleanly (`cargo build --release` succeeds—no syntax/type errors; only *semantic* faults are kept).
   - Filter out provably dead/unreachable code mutants (using basic line coverage from `llvm-cov` or `cargo tarpaulin` on the baseline run so every injected fault lies on an executed code path).

4. **Tests (`tests/test_fault_injector.py`)**:
   - Verify `.patch` generation, clean compilation of mutated crates, and accurate tagging across all five semantic divergence categories.
