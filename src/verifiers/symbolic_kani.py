"""Tier 3 - bounded symbolic checking with Kani (optional, deepest/most expensive).

A *harness* is a ``#[cfg(kani)]`` module appended to one source file. It builds
symbolic inputs (``kani::any()``), computes the reference specification and
asserts equivalence with the candidate function. The mutant is **caught** when
Kani reports a genuine verification failure.

Honest status model (``kani_status``)
-------------------------------------
``SUCCESS``      verified within the bound -> not caught
``FAILURE``      real counterexample (assertion / panic / overflow) -> **caught**
``UNWIND``       failure caused only by an insufficient unwinding bound -> *not*
                 a counterexample, so not caught (reported separately)
``TIMEOUT``      solver exceeded the time limit -> not caught
``UNSUPPORTED``  Kani missing, no harness, or harness does not cover the
                 mutated function -> check *not applicable* (``caught=None``)
``INVALID_HARNESS``  the harness does not verify on the **unmutated** baseline,
                 so any verdict on a mutant would be meaningless

Note: the build prompt said ``cargo kani --unwind <B>``. The documented flag is
``--default-unwind <B>``; this module uses that.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from actor_harness.config import Tier3Config
from actor_harness.llm import LlmClient, LlmLedger, PromptTemplate, extract_fenced
from actor_harness.proc import run_process
from actor_harness.workspace import Workspace

from .models import VERIFIER_KANI, CheckResult

HARNESS_MARKER = "// --- tlv kani harness (appended) ---"


@dataclass
class KaniHarness:
    utility: str
    target_file: str  # crate-relative file the harness is appended to
    code: str  # Rust code containing the #[cfg(kani)] module
    target_functions: list[str] = field(default_factory=list)  # empty = whole file
    baseline_validated: bool | None = None

    def covers(self, target_file: str, function: str | None) -> bool:
        if target_file != self.target_file:
            return False
        return not self.target_functions or (function in self.target_functions)

    def to_json(self) -> str:
        return json.dumps(
            {"utility": self.utility, "target_file": self.target_file, "target_functions": self.target_functions, "code": self.code},
            indent=2,
        ) + "\n"


def load_harness(harness_dir: Path, utility: str) -> KaniHarness | None:
    """Load ``<harness_dir>/<utility>/harness.json`` if present."""
    path = harness_dir / utility / "harness.json"
    if not path.is_file():
        return None
    d = json.loads(path.read_text(encoding="utf-8"))
    return KaniHarness(utility, d["target_file"], d["code"], list(d.get("target_functions", [])))


def generate_harness(
    client: LlmClient,
    template: PromptTemplate,
    *,
    utility: str,
    target_file: str,
    target_functions: list[str],
    reference_c_source: str,
    candidate_rust_function: str,
    unwind_bound: int,
    harness_dir: Path,
    ledger: LlmLedger | None = None,
) -> KaniHarness:
    """LLM-generated harness, produced once per utility and cached on disk."""
    cached = load_harness(harness_dir, utility)
    if cached:
        return cached
    system, user = template.render(
        unwind_bound=unwind_bound, reference_c_source=reference_c_source, candidate_rust_function=candidate_rust_function
    )
    resp = client.complete(system, user, max_tokens=4000)
    if ledger:
        ledger.add(utility, "kani_harness", resp)
    harness = KaniHarness(utility, target_file, extract_fenced(resp.text, "rust"), target_functions)
    out = harness_dir / utility
    out.mkdir(parents=True, exist_ok=True)
    (out / "harness.json").write_text(harness.to_json(), encoding="utf-8")
    return harness


# --------------------------------------------------------------------------- #
# output parsing
# --------------------------------------------------------------------------- #


def parse_kani_output(text: str) -> str:
    """Map Kani's textual output to ``SUCCESS`` / ``FAILURE`` / ``UNWIND`` / ``UNKNOWN``."""
    if re.search(r"VERIFICATION:?-?\s*SUCCESSFUL", text):
        return "SUCCESS"
    if re.search(r"VERIFICATION:?-?\s*FAILED", text):
        failed = re.findall(r"Status:\s*FAILURE\s*\n\s*-\s*Description:\s*\"([^\"]*)\"", text)
        only_unwind = bool(failed) and all("unwinding assertion" in d for d in failed)
        if only_unwind or ("unwinding failures" in text and not failed):
            return "UNWIND"
        return "FAILURE"
    return "UNKNOWN"


def kani_available() -> bool:
    if shutil.which("cargo") is None:
        return False
    res = run_process(["cargo", "kani", "--version"], cwd=".", stdin=None, timeout=60, inherit_env=True)
    return res.returncode == 0


def _append_harness(ws: Workspace, harness: KaniHarness) -> None:
    target = ws.root / harness.target_file
    text = target.read_text(encoding="utf-8")
    if HARNESS_MARKER not in text:
        target.write_text(text.rstrip("\n") + f"\n\n{HARNESS_MARKER}\n{harness.code}\n", encoding="utf-8")


def run_kani(ws: Workspace, harness: KaniHarness, cfg: Tier3Config, extra_args: list[str] | None = None):
    """Run Kani in the workspace; returns ``(status, ProcResult)``."""
    _append_harness(ws, harness)
    res = run_process(
        ["cargo", "kani", "--default-unwind", str(cfg.unwind_bound), *(extra_args or [])],
        cwd=ws.root, stdin=None, timeout=cfg.timeout_sec, inherit_env=True, max_output_bytes=256 * 1024 * 1024,
    )
    if res.timed_out:
        return "TIMEOUT", res
    status = parse_kani_output((res.stdout + res.stderr).decode("utf-8", "replace"))
    return ("FAILURE" if status == "UNKNOWN" and res.returncode != 0 else status), res


def validate_harness_on_baseline(ws: Workspace, harness: KaniHarness, cfg: Tier3Config) -> bool:
    """A usable harness must verify (SUCCESS) on the unmutated crate."""
    if not kani_available():
        return False
    status, _ = run_kani(ws, harness, cfg)
    harness.baseline_validated = status == "SUCCESS"
    return harness.baseline_validated


def run_tier3(ws: Workspace, harness: KaniHarness | None, mutant_file: str, mutant_function: str | None, cfg: Tier3Config) -> CheckResult:
    """Check one mutant (already applied to ``ws``) with Kani."""
    budget = f"unwind:{cfg.unwind_bound}"

    def na(status: str) -> CheckResult:
        return CheckResult(VERIFIER_KANI, budget, None, "UNSUPPORTED", details={"kani_status": status})

    if harness is None:
        return na("no harness for this utility")
    if not harness.covers(mutant_file, mutant_function):
        return na("harness does not cover the mutated function")
    if harness.baseline_validated is False:
        return na("INVALID_HARNESS")
    if not kani_available():
        return na("kani not installed")
    status, res = run_kani(ws, harness, cfg)
    return CheckResult(
        VERIFIER_KANI, budget, status == "FAILURE", status,
        res.wall_ms, res.cpu_user_ms, res.cpu_sys_ms, res.peak_rss_mb,
        details={"kani_status": status},
    )
