# Mini benchmark: `lnum`

A single-utility benchmark in the layout the loader expects, used for the tests and as a smoke test.

```text
lnum/
├── c_src/lnum.c        reference C program (compiled and tested)
├── rust_crate/         Rust translation
└── tests/*.json        the project's "existing tests" (7 CLI cases, generated from the C binary)
```

`lnum [-b] [-c] [-z] [--] [FILE...]` numbers lines per file, restarting at 1 for every file. `-b` skips empty
lines, `-c` prints a 32-bit rolling checksum to stderr, `-z` uses NUL line terminators. Exit status is 1 if a
file cannot be read and 2 for an invalid option.

The existing tests are intentionally realistic: they never exercise a missing file, raw non-UTF-8 bytes, or the
checksum value. Those are exactly the gaps in which injected faults (exit code swallowed, lossy UTF-8, wrapping
arithmetic) can escape, and which differential fuzzing is meant to close.

Run it with `make mini` (needs `cargo`). Note: the Rust crate was written to mirror the C program but has **not
been compiled** in the environment this project was authored in; if `tlv baseline` rejects it, the reason is
reported in `data/mini_baseline_manifest.json`.
