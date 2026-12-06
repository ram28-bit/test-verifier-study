# Changelog

## 0.1.0

Initial complete release, built from the original prompt pack.

### Added
- Complete implementation of all four build prompts (`src/`), a CLI (`tlv`), 130+ tests, a bundled example
  utility with C reference and Rust translation, and full documentation.
- Beyond the prompt pack: `confirmed` lying rate and detectable-mutant recall (equivalent-mutant mitigation);
  Wilson 95% intervals; counterexample minimisation; resumable evaluation; manifest with tool versions;
  strict configuration validation; `doctor` command; mini-benchmark config and `make mini`.

### Fixed (prompt pack)
- NUL / control bytes in four prompt files replaced by visible escapes.
- `cargo mutants --list-mutants` -> `--list`; `cargo kani --unwind` -> `--default-unwind`.
- Fuzz-seed schema (`file_contents_hex` vs `files`) made consistent.

### Changed
- `pydantic` / `typer` / `rich` replaced by `dataclasses` / `argparse` (see docs/BUILD_PROMPTS.md).
- Config gained clearly marked `[added]` keys (all with defaults); no original key or value changed.
