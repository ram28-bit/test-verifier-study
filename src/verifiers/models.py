"""Result model shared by all verification tiers."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Any

VERIFIER_TESTS = "existing_tests"
VERIFIER_FUZZ = "diff_fuzz"
VERIFIER_KANI = "kani"


@dataclass
class CheckResult:
    """Outcome and measured cost of one check on one mutant.

    ``caught`` is ``None`` when the check was not applicable (for example a
    Kani harness does not cover the mutated function); such checks are
    excluded from recall but counted as ``n_not_applicable``.
    """

    verifier: str
    budget_tier: str  # suite | inputs:<N> | seconds:<T> | unwind:<B>
    caught: bool | None
    status: str
    wall_clock_ms: float = 0.0
    cpu_user_ms: float = 0.0
    cpu_sys_ms: float = 0.0
    peak_rss_mb: float | None = None
    inputs_to_catch: int | None = None
    inputs_executed: int | None = None
    time_to_catch_ms: float | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> CheckResult:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})
