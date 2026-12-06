# How Often Do Tests Lie? A C-to-Rust Verifier Study

*Measuring silent semantic divergence in C-to-Rust translations, and the cost of catching it*

![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue)
![Platform: Linux | macOS](https://img.shields.io/badge/Platform-Linux%20%7C%20macOS-lightgrey)
![Tests: 137 Passing](https://img.shields.io/badge/Tests-137%20Passing-brightgreen)

Rust translations can pass every project test and still behave differently from the C program they replace. This repository quantifies that gap as **silent semantic divergence**. It starts from the ACToR benchmark of 63 C command-line utilities and their Rust translations, keeps only translations that pass their existing tests and agree with the C reference, injects known semantic faults, and measures which faults survive the existing tests, how much black-box differential fuzzing and bounded symbolic checking recover, and at what cost. The results feed a **cost-calibrated verification ladder**, exported as `artifacts/ladder_policy.json`: the cheapest ordering of checks that reaches a target recall on detectable faults, together with the Pareto front of expected cost against recall.

---

## Research Motivation & Verification Architecture

### The problem

Passing project tests establishes only an upper bound on functional equivalence (see *Rustine*). Divergences of this kind frequently pass unit and integration tests silently: UTF-8 lossy decoding in place of raw-byte handling (see *RustAssure*), integer wrapping and truncation, and exit-code swallowing.

### Approach

Known faults are injected into baseline translations with `cargo-mutants` and a targeted C-to-Rust semantic injector. Each mutant is evaluated by three verification tiers, which are compared on detection and cost. Tier 2 extends the I/O-equivalence paradigm of *Flourine* with controlled cost and recall curves. In a migration pipeline, the ladder is intended to replace repeated, expensive LLM retries with fast, high-recall verification gates.

**Research questions**

- **RQ1.** How often do existing tests miss injected faults?
- **RQ2.** Which fault classes escape most often?
- **RQ3.** What does additional verification recover, and at what cost?
- **RQ4.** Which ordering of checks minimizes expected cost for a target recall?

### Verification tiers

| | **Tier 1: Existing Test Suite** | **Tier 2: Black-Box Differential Fuzzing** | **Tier 3: Bounded Symbolic Checking via Kani** |
|---|---|---|---|
| **Mechanism** | `cargo test --release`, then every existing CLI test case run against the mutant | Generated inputs (argv, stdin including non-UTF-8 bytes, fixture files) run through both binaries | `#[cfg(kani)]` harness over symbolic inputs, asserting equivalence with a reference specification; run as `cargo kani --default-unwind <B>` |
| **Oracle** | The project's expected outputs | The C reference binary; no existing tests are needed | The reference specification in the harness |
| **Signal** | A failing test or CLI case. A timeout counts as caught. | First divergence in stdout, exit status, or file-system side effects. Stderr is compared byte for byte only in strict mode. | A verification failure within the unwind bound. Failures caused only by unwinding are reported separately, not as counterexamples. |
| **Cost profile** | One `cargo test` run plus the CLI cases per mutant | One campaign per mutant, reused across budgets of 50, 250, 1,000, and 5,000 inputs and of 0.5, 2, 10, and 30 seconds | Solver time per harness (default unwind bound 16, 60-second timeout); applies only where a validated harness covers the mutated function |
| **Role** | Baseline: how often existing tests lie | What additional black-box testing recovers | Deeper check where a harness exists |

### Metrics

- **Silent test escape:** an injected fault that the existing tests do not catch.
- **Test-lying rate:** silent escapes as a fraction of all injected faults, reported with a 95% Wilson interval.
- **Confirmed lying rate:** confirmed escapes divided by the faults that at least one check detects. A confirmed escape is a silent escape that another check detects. Faults that no check distinguishes are excluded rather than counted against the tests.

Both rates are reported. The raw rate is inflated by equivalent mutants, which are faults with no observable effect. The confirmed rate is a conservative, lower-bound-style estimate that treats undetected faults as equivalent.

### Fault corpus

The corpus combines `cargo-mutants` mutants, grouped into operator, return-value, match-arm, and other classes, with five semantic categories modeled on known C-to-Rust translation failure modes:

| Category | Modeled translation issue |
|---|---|
| `utf8_lossy_coercion` | Raw bytes routed through UTF-8 `String` conversion |
| `integer_overflow_or_sign_cast` | Wrapping arithmetic made saturating; signedness-flipping casts; narrowed bit masks |
| `c_string_nul_and_slice_bounds` | Off-by-one slice ends; NUL search and terminator handling |
| `exit_code_or_error_swallowing` | Non-zero exit codes and errors replaced by success or defaults |
| `state_or_flag_reset_omission` | Per-iteration state reset omitted inside loops |

---

## End-to-End Pipeline

```mermaid
flowchart TD
    A["Benchmark<br/>data/actor_bench/[utility]/<br/>c_src · rust_crate · tests"] -->|"tlv baseline"| B["Build C reference and Rust crate<br/>Accept translations that pass tests<br/>and agree with the C binary"]
    B --> C["data/verified_baseline_manifest.json"]
    C -->|"tlv inject"| D["Generate faults: cargo-mutants<br/>and semantic C-to-Rust injector<br/>Coverage filter · compile check"]
    D --> E["data/mutants/[repo]/<br/>patches and metadata.jsonl"]
    E -->|"tlv evaluate"| F["Per mutant: apply patch, build,<br/>run tiers, revert"]
    F --> T1["Tier 1: existing tests"]
    F --> T2["Tier 2: differential fuzzing"]
    F --> T3["Tier 3: Kani (optional)"]
    T1 --> G["runs/RUN_ID/<br/>mutant_results.jsonl<br/>verification_telemetry.jsonl"]
    T2 --> G
    T3 --> G
    G -->|"tlv analyze"| H["runs/RUN_ID/report/<br/>Tables 1–3 and figures"]
    G -->|"tlv optimize"| I["artifacts/ladder_policy.json"]
```

| Command | Reads → writes | Purpose |
|---|---|---|
| `tlv baseline` | Benchmark → `data/verified_baseline_manifest.json` | Builds the C reference and the Rust crate for each utility. A translation is accepted only if it passes `cargo test --release` (unless `--skip-cargo-test` is given), meets the expectations of every existing CLI test case, and agrees with the C binary on every case under the oracle's comparison rules. Rejections are recorded with a reason. |
| `tlv inject` | Manifest → `data/mutants/<repo>/` | Generates candidate faults from `cargo-mutants` (up to 30 per utility by default) and the semantic injector (5 per category by default). Keeps only faults on lines executed by the baseline tests, when coverage is available, and only faults that apply and compile. Each survivor is written as a patch with metadata. |
| `tlv evaluate --run-id ID` | Mutants → `runs/<run_id>/` | For each mutant, applies the patch to a scratch copy, builds it, runs the enabled tiers, and reverts. Results are appended as each mutant completes, and build failures are recorded rather than fatal. Re-running with the same ID skips mutants already recorded. |
| `tlv analyze --run-id ID` | `runs/<run_id>/` → `runs/<run_id>/report/` | Produces Tables 1–3 (CSV, Markdown, and LaTeX), two figures, and `summary.json`. |
| `tlv optimize --run-id ID` | `runs/<run_id>/` → `artifacts/ladder_policy.json` | Replays the measured outcomes down every admissible ladder, computes the Pareto front of expected cost against recall on detectable faults, and selects the cheapest ladder that reaches `ladder_optimizer.target_recall` (0.95 in the study configuration). If none does, the highest-recall ladder is selected and the policy file says so. |

---

## Verification & Artifact Status

> [!IMPORTANT]
> The Rust toolchain path (`cargo build`, `cargo test`, cargo-mutants, cargo-llvm-cov, and Kani) is implemented against those tools' documented interfaces. It was **not executed** in this release, because no Rust toolchain was available in the authoring environment. Output parsers for these tools are unit-tested on sample output. Running `make mini` on a machine with Rust is the check that confirms this path.

**Tested** means exercised by the automated test suite. **Implemented** means written against a tool's documented interface but not executed against it in this release.

| Component | Status | Notes |
|---|---|---|
| Byte-exact CLI oracle | Tested | stdout, exit status, optional stderr, and file-system side effects; timeouts; resource metering |
| Configuration loader | Tested | Strict validation with dotted-path error messages |
| Semantic fault injector | Tested | All five categories, exercised on the example crate; the optional LLM path was exercised with a stub client |
| Differential fuzzer | Tested | Deterministic input stream, cached C reference, checkpoints from one campaign, counterexample minimizer |
| Ladder optimizer | Tested | Replays measured outcomes; agrees with the closed-form expected-cost expression for constant stage costs |
| Cost telemetry, Tables 1–3, figures | Tested | |
| `tlv baseline` | Tested with stubbed Rust builds | The C reference is built for real; acceptance and rejection logic is exercised |
| `tlv inject` | Tested with stubbed cargo calls | Patch application, compile, coverage, and quota logic are exercised |
| `evaluate` → `analyze` → `optimize` | Verified end to end on a stand-in crate | Real processes, patch application, and fuzzing; only `cargo` is stubbed |
| `cargo build` and `cargo test` integration | Implemented; not executed | Requires a Rust toolchain |
| cargo-mutants, cargo-llvm-cov, and Kani integration | Implemented; not executed | Output parsers tested on sample output |
| Bundled Rust translation (`examples/mini_bench/lnum/rust_crate`) | Not compiled | Mirrors the C program; the C reference is compiled and tested |
| Anthropic adapter (`AnthropicClient`) | Implemented; not executed | Requires the `anthropic` SDK and `ANTHROPIC_API_KEY`; the test suite uses a stub client |
| `evaluate --jobs N` with N > 1 | Implemented; not covered by tests | Use `--jobs 1` for timing measurements |
| Test suite | 137 tests pass under `unittest` | pytest collection and the two property-based tests (collected when `hypothesis` is installed) have not been run |
| Platform | Tested on Linux (Ubuntu 24.04) | Targets Linux and macOS (POSIX). macOS has not been tested. Windows is not supported. |
| ACToR dataset | Not included | The loader assumes the layout in `docs/DATA_FORMAT.md` |

---

## Installation & Quick Start

### Core prerequisites

| Requirement | Version and notes |
|---|---|
| Python | 3.11 or newer (`requires-python = ">=3.11"`) |
| Python packages | `pyyaml` ≥ 6.0, `pandas` ≥ 2.0, `matplotlib` ≥ 3.7; installed with the package |
| Operating system | Linux or macOS (POSIX). Windows is not supported. |
| C compiler | `cc` by default, used to build the C reference binaries; change with `benchmark.c_compiler` |
| `patch` | GNU patch. The workspace uses GNU-specific options. |
| `make` | Used by the `make` targets and by C utilities that ship a Makefile |
| Rust toolchain (`cargo`, `rustc`) | Required by `tlv baseline`, `tlv evaluate`, and `make mini`. Not needed for `make test`. |

### Optional toolchain extensions

| Extension | Enables | If omitted |
|---|---|---|
| `cargo-mutants` ≥ 26.2 | cargo-mutants faults, using the per-mutant diffs in its listing | `tlv inject` prints a note and continues with semantic faults only. Earlier versions provide no diffs; their mutants are skipped and a note reports how many. |
| `cargo-llvm-cov` | Uncovered-line filter in `tlv inject` | The filter is not applied. Faults are kept with `covered: null`, and a note is printed. |
| `cargo-kani` | Tier 3 bounded symbolic checking | Tier 3 is recorded as not applicable (`caught: null`) and excluded from recall. |
| `anthropic` ≥ 0.40 and `ANTHROPIC_API_KEY` | LLM-injected faults (`tlv inject --llm-per-category`), LLM fuzz seeds (`tlv evaluate --llm`), and Kani harness generation (`tlv kani-harness`) | These options are unavailable. The deterministic pipeline is unchanged, and Tier 3 applies only where a harness file already exists. |

Each degradation is either printed as a note or recorded in the result files. None is skipped silently.

```bash
cargo install cargo-mutants                  # cargo-mutants >= 26.2
cargo install cargo-llvm-cov                 # then: rustup component add llvm-tools-preview
cargo install --locked kani-verifier         # then: cargo kani setup
python -m pip install -e ".[llm]"            # anthropic >= 0.40; export ANTHROPIC_API_KEY before use
```

### Validation and usage

```bash
# Environment (run from the project root)
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .

# Validation (no Rust toolchain required)
make test                  # expect "Ran 137 tests" and "OK"
make doctor                # lists external tools; exits non-zero if a required tool is missing

# Smoke test on the bundled example (requires cargo)
make mini

# Full benchmark (place the dataset under data/actor_bench/<utility>/ first)
tlv doctor
tlv baseline                       # add --skip-cargo-test for a faster, weaker filter
tlv inject                         # add --llm-per-category 2 for LLM-injected faults
tlv evaluate --run-id run_001      # resumable; --max-mutants N for a smoke run
tlv analyze --run-id run_001
tlv optimize --run-id run_001
```

> [!NOTE]
> `python -m pip install -e ".[dev]"` adds pytest (≥ 7.4), hypothesis (≥ 6.90), and ruff (≥ 0.5). With hypothesis installed, `make test` also collects the two property-based tests, so the test count changes. That configuration has not been run in this release.

> [!NOTE]
> Run `tlv` from the project root, or pass an absolute path to `--config`. The default configuration path is relative to the working directory. Without installing the package, use `PYTHONPATH=src python -m actor_harness.cli <command>`; the `make` targets set this automatically. `make` runs `python3` by default; select another interpreter with `make PY=python3.11 test`.

| Scope | Option | Effect |
|---|---|---|
| Global | `--config PATH` | Experiment configuration; default `configs/verifier_experiment_config.yaml`. Place before the subcommand. |
| Global | `-v`, `--verbose` | Debug-level logging |
| `tlv baseline` | `--only NAME [NAME ...]` | Restrict to the named utilities |
| `tlv baseline` | `--skip-cargo-test` | Skip `cargo test`: faster, but a weaker filter |
| `tlv inject` | `--only NAME [NAME ...]` | Restrict to the named utilities |
| `tlv inject` | `--llm-per-category N` | Add up to N LLM-injected faults per semantic category |
| `tlv evaluate` | `--run-id ID` (required) | Run identifier; reusing an ID resumes that run |
| `tlv evaluate` | `--only NAME [NAME ...]` | Restrict to the named utilities |
| `tlv evaluate` | `--max-mutants N` | Cap mutants per utility, for smoke runs |
| `tlv evaluate` | `--jobs N` | Evaluate utilities in parallel; adds timing noise |
| `tlv evaluate` | `--llm` | Generate LLM fuzz seeds, cached per utility |
| `tlv analyze` | `--run-id ID` (required), `--top-k N` | Maximum rows in Table 3 (default 10) |
| `tlv optimize` | `--run-id ID` (required), `--output PATH` | Policy path (default `artifacts/ladder_policy.json`) |
| `tlv kani-harness` | `UTILITY FILE FUNCTION` | Generate a Kani harness for one function, e.g. `tlv kani-harness <utility> src/main.rs <function>` |
| `tlv doctor` | none | Report availability of external tools |

---

## Generated Artifacts & Outputs

| Path | Contents |
|---|---|
| `data/verified_baseline_manifest.json` | Accepted and rejected utilities, with rejection reasons, paths, and tool versions |
| `data/mutants/<repo>/<mutant_id>.patch` | Unified diff for one fault; apply with `patch -p1` |
| `data/mutants/<repo>/metadata.jsonl` | One record per fault: source, category, location, rule, and coverage status |
| `data/mutants/index.jsonl` | Metadata for every repository, concatenated |
| `runs/<run_id>/mutant_results.jsonl` | One record per mutant: build status, every check's result, and the minimized counterexample |
| `runs/<run_id>/verification_telemetry.jsonl` | One record per mutant, verifier, and budget tier: wall-clock time, CPU time, peak memory, and cost |
| `runs/<run_id>/llm_ledger.json` | Token usage of LLM-assisted generation, by utility and purpose |
| `runs/<run_id>/run_meta.json` | Configuration, tool versions, and job count |
| `runs/<run_id>/report/table1_how_often_tests_lie.{csv,md,tex}` | Silent escapes by fault class, raw and confirmed lying rates, with 95% Wilson intervals |
| `runs/<run_id>/report/table2_detection_vs_cost.{csv,md,tex}` | Recall, mean latency, and cost per check and per detection, for all mutants and for test escapes, by verifier and budget tier |
| `runs/<run_id>/report/table3_case_studies.{csv,md,tex}` | Minimized counterexamples for faults the existing tests did not catch |
| `runs/<run_id>/report/fig_lying_rate_by_category.{png,pdf}` | Silent-escape rate by fault class, with 95% intervals |
| `runs/<run_id>/report/fig_detection_vs_cost.{png,pdf}` | Marginal recall on test-escaping faults against cost per check |
| `runs/<run_id>/report/summary.json` | Headline figures for the run |
| `artifacts/ladder_policy.json` | Recommended ladder, Pareto front, per-stage budgets and timeouts, and marginal recall per millisecond |
| `cache/fuzz_seeds/<utility>.json` | LLM-generated fuzz seeds, generated once per utility |
| `data/kani_harnesses/<utility>/harness.json` | Kani harness, appended to its target file; must verify on the unmutated crate |

Field-level schemas for every file are in [`docs/DATA_FORMAT.md`](docs/DATA_FORMAT.md). `make mini` writes to `runs/mini/`, `artifacts/mini/`, `build/mini/`, `cache/mini/`, and `data/mini_*`.

---

## Repository Layout, Configuration & Reproducibility

### Repository layout

```text
.
├── configs/
│   ├── verifier_experiment_config.yaml        study configuration
│   └── mini_bench_config.yaml                 smoke-test configuration
├── prompts/
│   ├── c2rust_semantic_fault_injection.txt    LLM-injected faults
│   ├── cli_differential_fuzz_grammar_gen.txt  LLM fuzz-seed generation
│   ├── kani_symbolic_harness_gen.txt          LLM Kani harness generation
│   └── build/                                 module specifications
├── src/
│   ├── actor_harness/     config, models, proc, cli_runner, dataset,
│   │                      filter_corpus, workspace, llm, cli
│   ├── fault_injection/   rust_source, semantic_mutator, cargo_mutants_runner,
│   │                      coverage, corpus_builder, models
│   ├── verifiers/         existing_tests, diff_fuzzer, symbolic_kani,
│   │                      run_ladder_eval, models
│   └── analysis/          cost_tracker, analyze_study, ladder_optimizer
├── tests/                 unittest-based test suite
├── examples/mini_bench/   single-utility example (lnum): C reference,
│                          Rust translation, existing CLI tests
├── docs/                  methodology, architecture, data formats, specification mapping
├── data/                  benchmark inputs, manifests, mutant corpus
├── runs/                  per-run results and reports
├── artifacts/             exported policies, including ladder_policy.json
├── Makefile
├── pyproject.toml
├── .gitignore
├── CHANGELOG.md
└── README.md
```

### Configuration

- **Strict validation.** Unknown keys, wrong types, and out-of-range values are rejected. Each error names the section, by dotted path, and the offending key.
- **Annotated additions.** Keys beyond the study specification are marked `[added]` in the YAML and have defaults.
- **Path resolution.** Relative paths resolve against the project root.
- **Two configurations.** `verifier_experiment_config.yaml` is the study configuration. `mini_bench_config.yaml` is the smoke-test configuration, with smaller budgets, Tier 3 disabled, and separate output paths.

> [!NOTE]
> The model name and LLM prices in `cost_model` are inputs that the code does not verify. Check them against the provider's current price list before reporting dollar figures.

### Reproducibility

- Fault sampling and the fuzz-input stream are deterministic given the configured seeds and toolchain versions.
- Each utility's fuzz-input stream is replayed unchanged against every one of its mutants.
- The C reference is cached within each utility's evaluation, but its measured time is still charged to every check, so caching does not lower cost figures.
- LLM-generated fuzz seeds and Kani harnesses are generated once per utility and cached. Their token usage is recorded in `llm_ledger.json`.
- Each run stores its configuration, tool versions, and job count in `run_meta.json`.
- Timings are wall-clock measurements. Use `--jobs 1`, the default, for the cleanest results.

### Threats to validity

The full list is in [`docs/METHODOLOGY.md`](docs/METHODOLOGY.md#threats-to-validity). The principal items are:

- **Synthetic faults.** Faults come from rules and optional LLM generation, filtered for compilation. The corpus favors local edits, so faults that require larger rewrites are underrepresented.
- **Equivalent mutants.** Some compiling faults do not change observable behavior. The confirmed rate and the detectable-fault denominator mitigate this, but a fault that no tier distinguishes is treated as equivalent.
- **Coverage filter.** Faults are restricted to lines executed by the baseline tests, which favors Tier 1. Without coverage tooling, the filter is skipped and `covered` is `null`.
- **Seed and budget dependence.** Fuzzing recall depends on the seed pool and budgets. The recall curves, not any single number, are the result.
- **Oracle strictness.** By default, stderr is compared by exit class only. Strict mode raises detection and also raises baseline rejections for cosmetically different messages.
- **Tier 3 scope.** Kani judges only mutants inside functions covered by a validated harness, so its recall is reported over applicable checks, with the not-applicable count alongside.
- **Timing and toolchain drift.** Wall-clock costs depend on hardware and load, and dollar figures are linear in the configured prices. cargo-mutants, Rust, and Kani versions change the generated mutants and results. Versions are recorded in the manifest and `run_meta.json`.
- **Dataset layout.** The loader assumes the layout in `docs/DATA_FORMAT.md`.

### Documentation

- [`docs/METHODOLOGY.md`](docs/METHODOLOGY.md): definitions, fairness decisions, cost model, ladder construction, and threats to validity
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): module map, data flow, and extension points
- [`docs/DATA_FORMAT.md`](docs/DATA_FORMAT.md): dataset layout and every file schema
- [`docs/BUILD_PROMPTS.md`](docs/BUILD_PROMPTS.md): mapping from the module specifications to the code, and the corrections applied to them
- [`CHANGELOG.md`](CHANGELOG.md): release history