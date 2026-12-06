# Data formats

Every file the pipeline reads or writes, with its schema. All JSON is UTF-8; all binary payloads
(`argv`, `stdin`, file contents) are **hex strings** so non-UTF-8 bytes survive.

## 1. Benchmark layout (input)

```text
data/actor_bench/<utility>/
├── c_src/        original C source; Makefile, CMakeLists.txt, or bare *.c files
├── rust_crate/   candidate translation (Cargo.toml, src/, ...)
└── tests/        existing project tests: *.json CLI cases (+ fixtures)
```

`build_c_reference` builds in a scratch copy: `make CC=.. CFLAGS=..` if a Makefile exists, else CMake, else
compiles every `*.c` together. The produced binary is copied to `build/<utility>/bin_c`. The Rust crate is built
with `cargo build --release --message-format=json` and the binary path is read from cargo's own JSON output
(`build/<utility>/bin_rust`).

If your ACToR copy uses another layout, change only `discover_tasks()` and `load_test_cases()` in
`src/actor_harness/dataset.py`.

## 2. Existing CLI test case (`tests/**/*.json`)

One object, or an array of objects, per file.

```json
{
  "name": "numbering_restarts_per_file",
  "argv": ["x.txt", "y.txt", {"hex": "ff61"}],
  "stdin_hex": "",
  "files": {"x.txt": {"text": "1\n2\n"}, "y.bin": "80818200"},
  "expected_stdout_hex": "20202020203109...",
  "expected_exit_code": 0
}
```

| Field | Meaning |
|---|---|
| `argv` | list; each element a string, or `{"hex": "..."}` for non-UTF-8 bytes (NUL is not allowed) |
| `stdin_hex` / `stdin_text` | standard input |
| `files` | name -> content, written into the work directory first. Content is a hex string, `{"hex": ...}` or `{"text": ...}`. Names must stay inside the work dir |
| `env` | optional extra environment variables |
| `expected_stdout_{hex,text,file}`, `expected_stderr_{hex,text,file}` | optional expectations (`_file` is relative to the JSON file) |
| `expected_exit_code` | optional integer |

A case with no expectations is still used for the C-vs-Rust comparison but cannot fail Tier 1.

## 3. Fuzz seed (`cache/fuzz_seeds/<utility>.json`)

A JSON array of the same invocation object (`description`, `argv`, `stdin_hex`, `files`), which is also the
schema requested from the LLM by `prompts/cli_differential_fuzz_grammar_gen.txt`.

## 4. Baseline manifest (`data/verified_baseline_manifest.json`)

```json
{
  "schema_version": 1, "benchmark": "actor_cli_63", "generated_at": "...", "tool_versions": {"cc": "...", "cargo": "..."},
  "n_accepted": 41, "n_rejected": 22,
  "accepted": [{"name": "...", "c_src": "...", "rust_crate": "...", "tests_dir": "...",
                "c_bin": "...", "rust_bin": "...", "n_cli_cases": 12, "cargo_test": "passed|skipped"}],
  "rejected": [{"name": "...", "reason": "c_build_failed|rust_build_failed|no_cli_test_cases|cargo_test_failed|existing_cli_test_failed|differs_from_c_reference", "detail": "..."}]
}
```

Paths inside `accepted` are stored relative to the manifest so it can be moved with the data.

## 5. Mutant corpus (`data/mutants/<repo>/`)

`<mutant_id>.patch` is a unified diff (apply with `patch -p1`). `metadata.jsonl` has one object per mutant;
`index.jsonl` is the concatenation over all repos.

| Field | Meaning |
|---|---|
| `mutant_id` | `<repo>-<cm\|sem>-<sha1[:10] of the patch>`, deterministic |
| `repo_name` | utility |
| `source` | `cargo_mutants` or `semantic_injector` |
| `fault_category` | see METHODOLOGY (4 cargo-mutants classes, 5 semantic categories) |
| `target_file`, `line_number`, `end_line`, `function` | location of the edit |
| `rule_id` | e.g. `utf8.write_all_lossy`, `cargo-mutants:BinaryOperator`, `llm:<category>` |
| `description` | human-readable edit |
| `compiles` | `true` for every stored mutant (non-compiling ones are dropped) |
| `covered` | `true` if on an executed line; `null` if coverage tooling was unavailable |
| `patch_path` | path of the `.patch` file |

## 6. Run results (`runs/<run_id>/mutant_results.jsonl`)

```json
{"run_id": "...", "mutant": {...metadata...}, "build_ok": true, "build_ms": 812.4,
 "checks": [CheckResult, ...],
 "counterexample": {"invocation": {...}, "original_size_bytes": 311, "minimized_size_bytes": 1,
                    "divergence": DivergenceDetail, "catch_index": 17} ,
 "error": null}
```

**CheckResult**: `verifier` (`existing_tests` | `diff_fuzz` | `kani`), `budget_tier`
(`suite` | `inputs:<N>` | `seconds:<T>` | `unwind:<B>`), `caught` (`true`/`false`/`null` = not applicable),
`status`, `wall_clock_ms`, `cpu_user_ms`, `cpu_sys_ms`, `peak_rss_mb`, `inputs_to_catch`, `inputs_executed`,
`time_to_catch_ms`, `details`.

**DivergenceDetail**: `kind` (`stdout`|`stderr`|`exit_code`|`fs`|`timeout`), `first_divergent_offset`,
`c_snippet_hex`, `rust_snippet_hex`, `c_exit`, `rust_exit`, `exit_code_delta`, `note`.

## 7. Telemetry (`runs/<run_id>/verification_telemetry.jsonl`)

One row per (mutant, verifier, budget tier):
`mutant_id, repo_name, fault_category, verifier_name, budget_tier, caught, inputs_to_catch, wall_clock_ms,
cpu_user_ms, cpu_sys_ms, peak_rss_mb, amortized_llm_tokens, amortized_llm_usd, total_check_usd`.

`runs/<run_id>/llm_ledger.json` holds raw one-time LLM token usage per utility and purpose
(`fuzz_grammar`, `kani_harness`, `fault_injection`).

## 8. Kani harness (`data/kani_harnesses/<utility>/harness.json`)

```json
{"utility": "...", "target_file": "src/main.rs", "target_functions": ["find_term"], "code": "#[cfg(kani)]\nmod verification { ... }"}
```

Appended to `target_file`. `target_functions` empty means the whole file. A harness must verify on the
**unmutated** crate or it is marked `INVALID_HARNESS` and ignored.

## 9. Ladder policy (`artifacts/ladder_policy.json`)

```json
{"schema_version": "1.0", "objective": "...", "selection_reason": "...", "source_run_id": "...",
 "n_mutants": 0, "n_detectable_mutants": 0,
 "recommended_ladder": {"stages": ["existing_tests[suite]", "diff_fuzz[inputs:1000]"],
   "p_catch_all_mutants": 0.0, "p_catch_detectable": 0.0, "expected_total_usd": 0.0, "expected_total_wall_ms": 0.0,
   "stages_detail": [{"order": 1, "verifier": "...", "budget_tier": "...", "timeout_ms": 0, "max_inputs": 0,
     "fraction_of_mutants_reaching": 0.0, "conditional_catch_prob": 0.0, "marginal_recall": 0.0,
     "marginal_recall_detectable": 0.0, "expected_marginal_usd": 0.0, "expected_marginal_ms": 0.0,
     "marginal_recall_per_ms": 0.0, "p95_stage_ms": 0.0}]},
 "pareto_front": [{"stages": [], "p_catch_all_mutants": 0.0, "p_catch_detectable": 0.0, "expected_total_usd": 0.0, "expected_total_wall_ms": 0.0}],
 "optimizer": {"target_recall": 0.95, "max_stages": 3, "tests_first": false}}
```

`marginal_recall_per_ms` is `null` when a stage that caught something took no measurable time. Never `Infinity`/`NaN`.
