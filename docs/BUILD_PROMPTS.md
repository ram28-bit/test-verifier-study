# Build prompts: mapping and corrections

`prompts/build/` holds the four original engineering build prompts (kept as the specification the code was
written against). This table shows where each requirement lives. `prompts/*.txt` are the three *runtime*
prompts, loaded by the code.

| Build prompt | Implemented in | Tests |
|---|---|---|
| `01_actor_cli_harness_and_baseline_filter.md` | `actor_harness/{dataset,cli_runner,filter_corpus,proc,models}.py` | `test_cli_runner`, `test_dataset_and_filter` |
| `02_semantic_fault_injector_and_cargo_mutants.md` | `fault_injection/*` | `test_semantic_mutator`, `test_rust_source`, `test_cargo_mutants_and_coverage`, `test_corpus_builder` |
| `03_verification_ladder_diff_fuzz_and_symbolic.md` | `verifiers/*` | `test_diff_fuzzer`, `test_kani_and_llm`, `test_end_to_end` |
| `04_cost_telemetry_and_ladder_optimizer.md` | `analysis/*` | `test_analysis`, `test_end_to_end` |

| Runtime prompt | Used by |
|---|---|
| `c2rust_semantic_fault_injection.txt` | `SemanticMutator.inject_with_llm` (`tlv inject --llm-per-category N`) |
| `cli_differential_fuzz_grammar_gen.txt` | `diff_fuzzer.generate_llm_seeds` (`tlv evaluate --llm`) |
| `kani_symbolic_harness_gen.txt` | `symbolic_kani.generate_harness` (`tlv kani-harness`) |

## Corrections applied to the original prompt pack

These are factual or encoding fixes; the intent of every prompt is unchanged.

1. **Corrupted bytes.** Four files contained literal NUL bytes (and one a stray U+0080 control character) where
   the text `\0` / `\x80` was meant. Tools treated those files as binary data and rendered them badly. They are
   now visible escapes.
2. **`cargo mutants --list-mutants --json`** (build prompt 02) -> **`cargo mutants --list --json`**, the real flag. Per-mutant
   unified diffs are included in that JSON from cargo-mutants 26.2.
3. **`cargo kani --unwind <B>`** (build prompt 03) -> **`cargo kani --default-unwind <B>`**, the documented flag.
   A failure caused only by an insufficient unwinding bound is not a counterexample and is reported separately.
4. **Fuzz-seed schema inconsistency** (`cli_differential_fuzz_grammar_gen.txt`): the rules mentioned a
   `file_contents_hex` key while the schema example used a `files` object. The prompt now describes the
   `files` object (name -> hex) and allows `{"hex": ...}` for non-UTF-8 `argv`, which the parser accepts.

## Deliberate deviations from the original tool list

The prompt pack named `pydantic`, `typer` and `rich`. The implementation uses `dataclasses` and `argparse`
instead (fewer dependencies, no install friction, identical behaviour: strict validation, subcommands).
`hypothesis` and `pytest` remain optional dev dependencies; the tests also run under plain `unittest`.

## Using the prompts with a coding agent

The build prompts can still be fed, in order, to a coding agent to regenerate or extend a module. Point the
agent at this repository first so it extends the existing code instead of rewriting it, and ask it to keep the
test-suite green.
