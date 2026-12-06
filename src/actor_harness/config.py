"""Typed, validated experiment configuration.

The YAML file is parsed into frozen dataclasses. Unknown keys, wrong types and
out-of-range values raise :class:`ConfigError` with the full dotted path of the
offending key, so a typo can never silently change an experiment.
"""

from __future__ import annotations

import dataclasses
import typing
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SEMANTIC_CATEGORIES: tuple[str, ...] = (
    "utf8_lossy_coercion",
    "integer_overflow_or_sign_cast",
    "c_string_nul_and_slice_bounds",
    "exit_code_or_error_swallowing",
    "state_or_flag_reset_omission",
)


class ConfigError(ValueError):
    """Raised when the experiment configuration is malformed."""


@dataclass(frozen=True)
class BenchmarkConfig:
    name: str = "actor_cli_63"
    data_dir: str = "data/actor_bench"
    require_byte_identical_stdout: bool = True
    require_byte_identical_stderr: bool = False
    require_exit_code_match: bool = True
    cli_timeout_sec: float = 5.0
    cargo_extra_args: list[str] = field(default_factory=list)
    c_compiler: str = "cc"
    c_optimization_flag: str = "-O2"
    c_build_timeout_sec: float = 300.0
    rust_build_timeout_sec: float = 900.0


@dataclass(frozen=True)
class FaultInjectionConfig:
    seed: int = 42
    max_cargo_mutants_per_repo: int = 30
    semantic_mutants_per_category: int = 5
    semantic_categories: list[str] = field(default_factory=lambda: list(SEMANTIC_CATEGORIES))
    filter_uncovered_lines: bool = True


@dataclass(frozen=True)
class Tier1Config:
    enabled: bool = True
    timeout_sec: float = 30.0


@dataclass(frozen=True)
class Tier2Config:
    enabled: bool = True
    input_budgets: list[int] = field(default_factory=lambda: [50, 250, 1000, 5000])
    max_wall_clock_sec: float = 30.0
    byte_mutation_rate: float = 0.35
    inject_invalid_utf8_prob: float = 0.25
    inject_nul_byte_prob: float = 0.15
    time_budgets_sec: list[float] = field(default_factory=lambda: [0.5, 2.0, 10.0, 30.0])
    seed: int = 42


@dataclass(frozen=True)
class Tier3Config:
    enabled: bool = True
    unwind_bound: int = 16
    timeout_sec: float = 60.0


@dataclass(frozen=True)
class VerifiersConfig:
    tier1_existing_tests: Tier1Config = field(default_factory=Tier1Config)
    tier2_diff_fuzz: Tier2Config = field(default_factory=Tier2Config)
    tier3_symbolic_kani: Tier3Config = field(default_factory=Tier3Config)


@dataclass(frozen=True)
class CostModelConfig:
    cpu_core_usd_per_sec: float = 0.0000111
    llm_seed_gen_model: str = "claude-haiku-4-5"
    llm_input_usd_per_1m: float = 0.80
    llm_output_usd_per_1m: float = 4.00


@dataclass(frozen=True)
class LadderOptimizerConfig:
    target_recall: float = 0.95
    max_stages: int = 3
    tests_first: bool = False


@dataclass(frozen=True)
class PathsConfig:
    build_dir: str = "build"
    mutants_dir: str = "data/mutants"
    baseline_manifest: str = "data/verified_baseline_manifest.json"
    runs_dir: str = "runs"
    artifacts_dir: str = "artifacts"
    cache_dir: str = "cache"
    prompts_dir: str = "prompts"
    kani_harness_dir: str = "data/kani_harnesses"


@dataclass(frozen=True)
class ExperimentConfig:
    benchmark: BenchmarkConfig = field(default_factory=BenchmarkConfig)
    fault_injection: FaultInjectionConfig = field(default_factory=FaultInjectionConfig)
    verifiers: VerifiersConfig = field(default_factory=VerifiersConfig)
    cost_model: CostModelConfig = field(default_factory=CostModelConfig)
    ladder_optimizer: LadderOptimizerConfig = field(default_factory=LadderOptimizerConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    #: Directory that relative paths resolve against. Set by :func:`load_config`.
    root: Path = field(default_factory=Path.cwd)

    def resolve(self, relative: str | Path) -> Path:
        """Resolve a configured path against the project root."""
        p = Path(relative)
        return p if p.is_absolute() else (self.root / p)


# --------------------------------------------------------------------------- #
# generic dataclass <- mapping conversion
# --------------------------------------------------------------------------- #


def _coerce(tp: Any, value: Any, where: str) -> Any:
    origin = typing.get_origin(tp)
    if origin is list:
        (item_tp,) = typing.get_args(tp)
        if not isinstance(value, list):
            raise ConfigError(f"{where}: expected a list, got {type(value).__name__}")
        return [_coerce(item_tp, v, f"{where}[{i}]") for i, v in enumerate(value)]
    if tp is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"{where}: expected true/false, got {value!r}")
        return value
    if tp is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{where}: expected an integer, got {value!r}")
        return value
    if tp is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{where}: expected a number, got {value!r}")
        return float(value)
    if tp is str:
        if not isinstance(value, str):
            raise ConfigError(f"{where}: expected a string, got {value!r}")
        return value
    return value


def _from_dict(cls: type, data: Any, where: str) -> Any:
    if data is None:
        data = {}
    if not isinstance(data, Mapping):
        raise ConfigError(f"{where}: expected a mapping, got {type(data).__name__}")
    names = {f.name for f in dataclasses.fields(cls) if f.name != "root"}
    unknown = sorted(set(data) - names)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {unknown}; valid keys are {sorted(names)}")
    hints = typing.get_type_hints(cls)
    kwargs: dict[str, Any] = {}
    for key, value in data.items():
        tp = hints[key]
        sub = f"{where}.{key}" if where else key
        kwargs[key] = _from_dict(tp, value, sub) if dataclasses.is_dataclass(tp) else _coerce(tp, value, sub)
    return cls(**kwargs)


def _validate(cfg: ExperimentConfig) -> None:
    def need(cond: bool, msg: str) -> None:
        if not cond:
            raise ConfigError(msg)

    b = cfg.benchmark
    need(b.cli_timeout_sec > 0, "benchmark.cli_timeout_sec must be > 0")
    need(b.c_build_timeout_sec > 0 and b.rust_build_timeout_sec > 0, "build timeouts must be > 0")

    f = cfg.fault_injection
    need(f.max_cargo_mutants_per_repo >= 0, "fault_injection.max_cargo_mutants_per_repo must be >= 0")
    need(f.semantic_mutants_per_category >= 0, "fault_injection.semantic_mutants_per_category must be >= 0")
    bad = sorted(set(f.semantic_categories) - set(SEMANTIC_CATEGORIES))
    need(not bad, f"fault_injection.semantic_categories: unknown categories {bad}")

    t1 = cfg.verifiers.tier1_existing_tests
    need(t1.timeout_sec > 0, "verifiers.tier1_existing_tests.timeout_sec must be > 0")

    t2 = cfg.verifiers.tier2_diff_fuzz
    need(len(t2.input_budgets) > 0, "tier2_diff_fuzz.input_budgets must not be empty")
    need(all(n > 0 for n in t2.input_budgets), "tier2_diff_fuzz.input_budgets must be positive")
    need(t2.input_budgets == sorted(set(t2.input_budgets)), "tier2_diff_fuzz.input_budgets must be strictly ascending")
    need(all(t > 0 for t in t2.time_budgets_sec), "tier2_diff_fuzz.time_budgets_sec must be positive")
    need(t2.time_budgets_sec == sorted(set(t2.time_budgets_sec)), "tier2_diff_fuzz.time_budgets_sec must be strictly ascending")
    need(t2.max_wall_clock_sec > 0, "tier2_diff_fuzz.max_wall_clock_sec must be > 0")
    for name in ("byte_mutation_rate", "inject_invalid_utf8_prob", "inject_nul_byte_prob"):
        v = getattr(t2, name)
        need(0.0 <= v <= 1.0, f"tier2_diff_fuzz.{name} must be within [0, 1], got {v}")

    t3 = cfg.verifiers.tier3_symbolic_kani
    need(t3.unwind_bound > 0 and t3.timeout_sec > 0, "tier3_symbolic_kani bounds must be > 0")

    c = cfg.cost_model
    need(c.cpu_core_usd_per_sec >= 0, "cost_model.cpu_core_usd_per_sec must be >= 0")
    need(c.llm_input_usd_per_1m >= 0 and c.llm_output_usd_per_1m >= 0, "cost_model LLM prices must be >= 0")

    lo = cfg.ladder_optimizer
    need(0.0 < lo.target_recall <= 1.0, "ladder_optimizer.target_recall must be within (0, 1]")
    need(lo.max_stages >= 1, "ladder_optimizer.max_stages must be >= 1")


def config_from_dict(data: Mapping[str, Any] | None, root: Path | None = None) -> ExperimentConfig:
    """Build and validate a configuration from an already-parsed mapping."""
    cfg = _from_dict(ExperimentConfig, data or {}, "")
    if root is not None:
        cfg = dataclasses.replace(cfg, root=Path(root))
    _validate(cfg)
    return cfg


def load_config(path: str | Path, root: Path | None = None) -> ExperimentConfig:
    """Load a YAML config. ``root`` defaults to the parent of the file's directory."""
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if root is None:
        root = path.resolve().parent.parent
    return config_from_dict(data, root=root)
