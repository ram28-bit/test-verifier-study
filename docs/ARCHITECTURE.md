# Architecture

## Package map

| Package | Module | Responsibility |
|---|---|---|
| `actor_harness` | `config` | typed, validated YAML configuration |
| | `models` | `CliInvocation` (hashable, byte-safe), `ExecutionResult`, `DivergenceDetail`, `DifferentialOutcome` |
| | `proc` | measured subprocess runner (`wait4` rusage, process-group timeout, output cap) |
| | `cli_runner` | byte-exact oracle: `Executor`, `compare_executions`, `run_cli_pair`, `CliOracleRunner` |
| | `dataset` | benchmark discovery, test-case loading, C and Rust builders |
| | `filter_corpus` | baseline filter and manifest I/O |
| | `workspace` | scratch crate copy; apply/revert patches in place (keeps cargo's incremental state) |
| | `llm` | `LlmClient` protocol, prompt templates, token ledger, optional Anthropic adapter |
| | `cli` | the `tlv` command |
| `fault_injection` | `rust_source` | comment/literal masking, delimiter matching, fn/loop/test ranges |
| | `semantic_mutator` | five-category rule engine, deterministic sampling, optional LLM path |
| | `cargo_mutants_runner` | `cargo mutants --list --json`, classification, stratified sampling |
| | `coverage` | baseline line coverage (llvm-cov replay / tarpaulin parser) |
| | `corpus_builder` | coverage + patch + compile filters; writes the corpus |
| | `models` | `MutantRecord`, patch writing/reading |
| `verifiers` | `existing_tests` | Tier 1 |
| | `diff_fuzzer` | Tier 2: seeds, byte mutation, deterministic corpus, campaigns, checkpoints, minimiser |
| | `symbolic_kani` | Tier 3: harness handling and honest result mapping |
| | `run_ladder_eval` | runs all tiers per mutant; resumable; writes results + telemetry |
| | `models` | `CheckResult` |
| `analysis` | `cost_tracker` | telemetry rows, cost model, LLM amortisation |
| | `analyze_study` | Tables 1-3, figures, statistics |
| | `ladder_optimizer` | Pareto ladder synthesis and policy export |

Dependency direction: `analysis -> verifiers -> fault_injection -> actor_harness`; `actor_harness` imports
nothing from the others (the CLI imports them lazily).

## Design choices worth knowing

- **Bytes everywhere.** Nothing decodes `argv`/`stdin`/files to text; hex is used only at the JSON boundary.
- **Pure functions at the edges.** Comparison (`compare_executions`), checkpoint derivation (`derive_checks`),
  parsers (cargo JSON, coverage, Kani output) and the optimizer are pure and unit-tested without any toolchain.
- **External tools behind narrow seams.** `cargo_build`, `run_cargo_test`, `CoverageProvider`,
  `LlmClient` and the cargo-mutants lister can each be replaced; the tests do exactly that.
- **Failure is data, not an exception.** A missing optional tool, a non-compiling mutant, a failed patch, an
  invalid Kani harness: each is recorded (`notes`, `error`, `caught = null`) and the run continues.
- **Dependencies kept minimal** (`pyyaml`, `pandas`, `matplotlib`): argparse and dataclasses replace a CLI
  framework and a validation library; tables are rendered by small local functions.

## Extending

| To add | Do this |
|---|---|
| a fault rule | write `SourceView -> Iterator[Candidate]`, register it in `RULES` (`semantic_mutator.py`), add a test |
| a fault category | add it to `SEMANTIC_CATEGORIES` (`config.py`) and register rules |
| a verifier | return `CheckResult` rows from a new module; add the family to `VERIFIER_ORDER`; the analysis and optimizer pick it up from telemetry |
| another coverage tool | implement `CoverageProvider.covered_lines` |
| another dataset layout | change `discover_tasks` / `load_test_cases` |
| another LLM provider | implement `LlmClient.complete` |
