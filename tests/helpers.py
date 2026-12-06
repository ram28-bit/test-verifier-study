"""Shared test helpers: executable mock programs and tiny fixtures."""

from __future__ import annotations

import os
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CRATE = ROOT / "examples" / "mini_bench" / "lnum" / "rust_crate"
EXAMPLE_C_SRC = ROOT / "examples" / "mini_bench" / "lnum" / "c_src"
CONFIG_PATH = ROOT / "configs" / "verifier_experiment_config.yaml"


def make_script(directory: Path, name: str, body: str) -> Path:
    """Write an executable Python script that acts as a mock command-line binary."""
    path = Path(directory) / name
    path.write_text(f"#!{sys.executable}\nimport os, sys\n{textwrap.dedent(body)}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def write_stdout(data: bytes, code: int = 0) -> str:
    return f"sys.stdout.buffer.write({data!r}); sys.stdout.flush(); sys.exit({code})"
