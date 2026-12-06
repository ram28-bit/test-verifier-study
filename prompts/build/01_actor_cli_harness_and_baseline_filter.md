# Build Prompt 01: ACToR CLI Harness & Test-Passing Baseline Filter

## Objective
Build the project scaffold (`src/actor_harness/`) and black-box CLI execution oracle for **ACToR's 63 real-world C command-line utilities** and their candidate Rust translations, filtering for translations that pass 100% of existing project tests.

## Requirements

1. **Repository Scaffold**:
   - Initialize a clean Python 3.11+ project (`pyproject.toml`, `src/actor_harness/`, `src/fault_injection/`, `src/verifiers/`, `src/analysis/`, `prompts/`, `configs/`, `tests/`).
   - Dependencies: `pydantic`, `pyyaml`, `rich`, `typer`, `pytest`, `hypothesis`, `pandas`, `matplotlib`.

2. **ACToR Benchmark Loader (`src/actor_harness/dataset.py`)**:
   - Load ACToR's 63 command-line utility tasks (`data/actor_bench/`), each containing:
     - Original C source (`c_src/`) and build script (`Makefile` / `CMakeLists.txt`).
     - Candidate Rust translation crate (`rust_crate/`).
     - Existing project test suite (`tests/` CLI test cases, fixture input files, expected outputs).
   - Validate that every C utility compiles cleanly into a reference binary (`bin_c`) with `gcc`/`clang -O2` and every Rust crate builds cleanly into `bin_rust` with `cargo build --release`.

3. **Byte-Exact Black-Box CLI Execution Oracle (`src/actor_harness/cli_runner.py`)**:
   - Implement `run_cli_pair(c_bin, rust_bin, test_case: CliInvocation) -> DifferentialOutcome`:
     - Execute `c_bin` and `rust_bin` in isolated temporary working directories pre-populated with identical input fixture files (`stdin` as raw `bytes`, `argv` as raw `list[bytes]`/`list[str]`, controlled `env`, and strict timeout).
     - Compare outcomes using **strict byte-level equivalence**:
       - `stdout_match`: `c_res.stdout == rust_res.stdout` (exact raw byte equality—never decode to UTF-8 before comparing, so subtle encoding divergences are caught).
       - `stderr_match`: configurable strict byte match or exit-class match (`c_res.stderr == rust_res.stderr`).
       - `exit_code_match`: `c_res.returncode == rust_res.returncode`.
       - `fs_side_effects_match`: SHA-256 comparison of any output files created or modified in the working directory.
     - Capture structured diffs (first divergent byte offset, hex snippet, exit code delta) when a mismatch occurs.

4. **Test-Passing Corpus Filter (`src/actor_harness/filter_corpus.py`)**:
   - Run all existing project tests on every ACToR utility.
   - Export `data/verified_baseline_manifest.json` containing only the C/Rust utility pairs that pass **100% of existing project tests** AND match the C reference binary on all existing test cases. These become the clean "ground-truth passing translations" into which we inject controlled semantic faults.

5. **Unit Tests (`tests/test_cli_runner.py`)**:
   - Test `CliOracleRunner` on mock C/Rust binaries verifying detection of:
     - 1-byte `stdout` divergence (`0xff` raw byte vs `0xef 0xbf 0xbd` UTF-8 replacement character).
     - Exit code mismatch (`0` vs `1`).
     - Output file byte mismatch.
