"""Publication tables and figures answering "How often do tests lie?".

Outputs (``runs/<run_id>/report/``), each as CSV + Markdown + LaTeX:

``table1_how_often_tests_lie``   silent escapes overall and per fault class
``table2_detection_vs_cost``     recall, latency, $/check and $/detection per check
``table3_case_studies``          concrete counterexamples tests missed but fuzzing caught
``fig_lying_rate_by_category``   Table 1 as a bar chart with 95 % CIs
``fig_detection_vs_cost``        marginal recall on test-escapes vs cost per check
``summary.json``                 headline numbers

Definitions
-----------
*Silent test escape*   a mutant the existing tests did **not** catch.
*Test-lying rate*      escapes / all mutants (Wilson 95 % interval).
*Confirmed escape*     an escape that at least one other check caught - proof
                       the fault is observable, i.e. **not** an equivalent mutant.
*Confirmed lying rate* confirmed escapes / (tests-caught + confirmed escapes).
                       This is a conservative figure: mutants no check can
                       distinguish are excluded from the denominator rather
                       than being counted as test failures.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

from verifiers.models import VERIFIER_FUZZ, VERIFIER_KANI, VERIFIER_TESTS  # noqa: E402

CARGO_ORDER = ["cargo_mutants_operator", "cargo_mutants_return_value", "cargo_mutants_match_arm", "cargo_mutants_other"]
SEMANTIC_ORDER = [
    "utf8_lossy_coercion", "integer_overflow_or_sign_cast", "c_string_nul_and_slice_bounds",
    "exit_code_or_error_swallowing", "state_or_flag_reset_omission",
]
VERIFIER_ORDER = {VERIFIER_TESTS: 0, VERIFIER_FUZZ: 1, VERIFIER_KANI: 2}


class AnalysisError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #


def load_run(run_dir: str | Path) -> tuple[pd.DataFrame, pd.DataFrame, list[dict[str, Any]]]:
    """Return ``(mutants, checks, raw_rows)`` for a finished run."""
    run_dir = Path(run_dir)
    results = run_dir / "mutant_results.jsonl"
    telemetry = run_dir / "verification_telemetry.jsonl"
    if not results.exists() or not telemetry.exists():
        raise AnalysisError(f"{run_dir} lacks mutant_results.jsonl / verification_telemetry.jsonl; run `tlv evaluate` first")
    rows = [json.loads(line) for line in results.read_text(encoding="utf-8").splitlines() if line.strip()]
    mutants = pd.DataFrame(
        [
            {
                "mutant_id": r["mutant"]["mutant_id"], "repo_name": r["mutant"]["repo_name"], "source": r["mutant"]["source"],
                "fault_category": r["mutant"]["fault_category"], "build_ok": r["build_ok"],
                "description": r["mutant"].get("description", ""),
            }
            for r in rows
        ]
    )
    checks = pd.DataFrame([json.loads(line) for line in telemetry.read_text(encoding="utf-8").splitlines() if line.strip()])
    if mutants.empty or checks.empty:
        raise AnalysisError("run contains no evaluated mutants")
    ok = set(mutants.loc[mutants["build_ok"], "mutant_id"])
    mutants = mutants[mutants["build_ok"]].reset_index(drop=True)
    checks = checks[checks["mutant_id"].isin(ok)].copy()
    checks["caught"] = checks["caught"].astype("boolean")
    return mutants, checks, rows


# --------------------------------------------------------------------------- #
# statistics
# --------------------------------------------------------------------------- #


def wilson_interval(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion (returns fractions)."""
    if n == 0:
        return math.nan, math.nan
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def tier_sort_key(tier: str) -> tuple[int, float]:
    kind, _, val = tier.partition(":")
    order = {"suite": 0, "inputs": 1, "seconds": 2, "unwind": 3}.get(kind, 9)
    try:
        return order, float(val) if val else 0.0
    except ValueError:
        return order, 0.0


# --------------------------------------------------------------------------- #
# per-mutant outcome frame
# --------------------------------------------------------------------------- #


def mutant_outcomes(mutants: pd.DataFrame, checks: pd.DataFrame) -> pd.DataFrame:
    """One row per mutant: did tests catch it, and did any other check?"""
    tests = checks[checks["verifier_name"] == VERIFIER_TESTS].drop_duplicates("mutant_id").set_index("mutant_id")["caught"]
    others = checks[(checks["verifier_name"] != VERIFIER_TESTS) & (checks["caught"] == True)]  # noqa: E712
    other_caught = set(others["mutant_id"])
    df = mutants.copy()
    df["tests_caught"] = df["mutant_id"].map(tests)
    df = df[df["tests_caught"].notna()].copy()
    df["tests_caught"] = df["tests_caught"].astype(bool)
    df["escape"] = ~df["tests_caught"]
    df["other_caught"] = df["mutant_id"].isin(other_caught)
    df["confirmed_escape"] = df["escape"] & df["other_caught"]
    return df


# --------------------------------------------------------------------------- #
# tables
# --------------------------------------------------------------------------- #


def _t1_row(label: str, d: pd.DataFrame) -> dict[str, Any]:
    n = len(d)
    esc = int(d["escape"].sum())
    conf = int(d["confirmed_escape"].sum())
    caught = n - esc
    lo, hi = wilson_interval(esc, n)
    denom = caught + conf
    return {
        "fault_class": label,
        "injected_faults": n,
        "caught_by_existing_tests": caught,
        "silent_escapes": esc,
        "test_lying_rate_pct": 100.0 * esc / n if n else math.nan,
        "ci95_low_pct": 100.0 * lo,
        "ci95_high_pct": 100.0 * hi,
        "confirmed_escapes": conf,
        "undetected_by_any_check": esc - conf,
        "confirmed_lying_rate_pct": 100.0 * conf / denom if denom else math.nan,
    }


def table1(mutants: pd.DataFrame, checks: pd.DataFrame, semantic_order: list[str] | None = None) -> pd.DataFrame:
    """Table 1 - How often do tests lie? Overall, per source and per fault class."""
    out = mutant_outcomes(mutants, checks)
    rows = [_t1_row("ALL FAULTS", out)]
    for source, label in (("cargo_mutants", "cargo-mutants (all)"), ("semantic_injector", "C-to-Rust semantic injector (all)")):
        sub = out[out["source"] == source]
        if len(sub):
            rows.append(_t1_row(label, sub))
    present = list(out["fault_category"].unique())
    order = [c for c in CARGO_ORDER + (semantic_order or SEMANTIC_ORDER) if c in present]
    order += sorted(c for c in present if c not in order)
    for cat in order:
        rows.append(_t1_row(cat, out[out["fault_category"] == cat]))
    return pd.DataFrame(rows)


def table2(checks: pd.DataFrame) -> pd.DataFrame:
    """Table 2 - detection rate vs. cost per check and per detected fault."""
    tests = checks[checks["verifier_name"] == VERIFIER_TESTS].drop_duplicates("mutant_id").set_index("mutant_id")["caught"]
    escapes = set(tests[tests == False].index)  # noqa: E712
    rows = []
    for (verifier, tier), g in checks.groupby(["verifier_name", "budget_tier"]):
        for population in ("all mutants", "test escapes"):
            if population == "test escapes":
                if verifier == VERIFIER_TESTS:
                    continue
                g_pop = g[g["mutant_id"].isin(escapes)]
            else:
                g_pop = g
            applicable = g_pop[g_pop["caught"].notna()]
            n = len(applicable)
            det = int((applicable["caught"] == True).sum())  # noqa: E712
            total_cost = float(applicable["total_check_usd"].sum())
            rows.append({
                "verifier": verifier, "budget_tier": tier, "population": population,
                "n_checks": n, "n_not_applicable": len(g_pop) - n, "detections": det,
                "recall_pct": 100.0 * det / n if n else math.nan,
                "mean_wall_clock_ms": float(applicable["wall_clock_ms"].mean()) if n else math.nan,
                "mean_cost_per_check_usd": total_cost / n if n else math.nan,
                "cost_per_detection_usd": total_cost / det if det else math.nan,
            })
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["_k"] = list(zip(df["verifier"].map(VERIFIER_ORDER), df["budget_tier"].map(tier_sort_key), df["population"]))
    return df.sort_values("_k").drop(columns="_k").reset_index(drop=True)


def table3(rows: list[dict[str, Any]], mutants: pd.DataFrame, checks: pd.DataFrame, top_k: int = 10, per_class: int = 2) -> pd.DataFrame:
    """Table 3 - concrete counterexamples: tests passed, differential fuzzing caught."""
    out = mutant_outcomes(mutants, checks)
    escaped = set(out.loc[out["escape"], "mutant_id"])
    cases = []
    for r in rows:
        ce = r.get("counterexample")
        mid = r["mutant"]["mutant_id"]
        if not ce or mid not in escaped:
            continue
        inv, div = ce["invocation"], ce.get("divergence") or {}
        stdin_hex = inv.get("stdin_hex", "")
        cases.append({
            "mutant_id": mid, "repo": r["mutant"]["repo_name"], "fault_class": r["mutant"]["fault_category"],
            "fault": r["mutant"].get("description", ""),
            "argv": json.dumps(inv.get("argv", [])),
            "stdin_hex": stdin_hex[:64] + ("..." if len(stdin_hex) > 64 else ""),
            "stdin_bytes": len(stdin_hex) // 2,
            "divergence": div.get("kind", ""),
            "first_diff_offset": div.get("first_divergent_offset"),
            "c_bytes_hex": div.get("c_snippet_hex", ""), "rust_bytes_hex": div.get("rust_snippet_hex", ""),
            "c_exit": div.get("c_exit"), "rust_exit": div.get("rust_exit"),
            "inputs_to_catch": ce.get("catch_index"),
            "_size": ce.get("minimized_size_bytes", 0),
        })
    df = pd.DataFrame(cases)
    if df.empty:
        return df
    df = df.sort_values(["_size", "inputs_to_catch"]).groupby("fault_class", sort=False).head(per_class)
    return df.sort_values(["_size", "inputs_to_catch"]).head(top_k).drop(columns="_size").reset_index(drop=True)


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #


def _fmt(v: Any, floatfmt: str) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "-"
    if isinstance(v, float):
        return format(v, floatfmt)
    return str(v)


def df_to_markdown(df: pd.DataFrame, floatfmt: str = ".3g") -> str:
    if df.empty:
        return "_(no data)_\n"
    cols = [str(c) for c in df.columns]
    lines = ["| " + " | ".join(cols) + " |", "|" + "|".join("---" for _ in cols) + "|"]
    for _, row in df.iterrows():
        lines.append("| " + " | ".join(_fmt(v, floatfmt).replace("|", "\\|") for v in row) + " |")
    return "\n".join(lines) + "\n"


_LATEX_ESC = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_", "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}


def latex_escape(text: str) -> str:
    return "".join(_LATEX_ESC.get(ch, ch) for ch in text)


def df_to_latex(df: pd.DataFrame, caption: str, label: str, floatfmt: str = ".3g") -> str:
    if df.empty:
        return "% (no data)\n"
    cols = list(df.columns)
    out = ["\\begin{table}[t]", "\\centering", "\\small", f"\\begin{{tabular}}{{{'l' * len(cols)}}}", "\\toprule",
           " & ".join(latex_escape(str(c)) for c in cols) + " \\\\", "\\midrule"]
    for _, row in df.iterrows():
        out.append(" & ".join(latex_escape(_fmt(v, floatfmt)) for v in row) + " \\\\")
    out += ["\\bottomrule", "\\end{tabular}", f"\\caption{{{latex_escape(caption)}}}", f"\\label{{{label}}}", "\\end{table}", ""]
    return "\n".join(out)


def write_table(df: pd.DataFrame, out_dir: Path, stem: str, caption: str) -> dict[str, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = {"csv": out_dir / f"{stem}.csv", "md": out_dir / f"{stem}.md", "tex": out_dir / f"{stem}.tex"}
    df.to_csv(paths["csv"], index=False)
    paths["md"].write_text(f"**{caption}**\n\n" + df_to_markdown(df), encoding="utf-8")
    paths["tex"].write_text(df_to_latex(df, caption, "tab:" + re.sub(r"[^a-z0-9]+", "-", stem)), encoding="utf-8")
    return {k: str(v) for k, v in paths.items()}


# --------------------------------------------------------------------------- #
# figures
# --------------------------------------------------------------------------- #


def fig_lying_rate(t1: pd.DataFrame, path: Path) -> None:
    d = t1.iloc[::-1]
    fig, ax = plt.subplots(figsize=(8, max(2.5, 0.45 * len(d) + 1)))
    err = [d["test_lying_rate_pct"] - d["ci95_low_pct"], d["ci95_high_pct"] - d["test_lying_rate_pct"]]
    ax.barh(d["fault_class"], d["test_lying_rate_pct"], xerr=err, color="#4c72b0", capsize=3)
    ax.set_xlabel("Silent test escapes (% of injected faults), 95% Wilson CI")
    ax.set_xlim(0, 100)
    ax.set_title("How often do existing tests lie?")
    fig.tight_layout()
    fig.savefig(path, dpi=200)
    fig.savefig(path.with_suffix(".pdf"))
    plt.close(fig)


def fig_detection_vs_cost(t2: pd.DataFrame, path: Path) -> None:
    d = t2[(t2["population"] == "test escapes") & t2["recall_pct"].notna()]
    fig, ax = plt.subplots(figsize=(7, 4.5))
    for verifier, g in d.groupby("verifier"):
        ax.scatter(g["mean_cost_per_check_usd"], g["recall_pct"], label=verifier, s=40)
        for _, r in g.iterrows():
            ax.annotate(r["budget_tier"], (r["mean_cost_per_check_usd"], r["recall_pct"]), fontsize=7, xytext=(3, 3), textcoords="offset points")
    positive = d["mean_cost_per_check_usd"] > 0
    if positive.any():
        ax.set_xscale("log")
    ax.set_xlabel("Mean cost per check (USD)")
    ax.set_ylabel("Marginal recall on test-escaping faults (%)")
    ax.set_ylim(0, 100)
    ax.grid(alpha=0.3)
    ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=200)
    fig.savefig(path.with_suffix(".pdf"))
    plt.close(fig)


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #


def analyze_run(run_dir: str | Path, top_k: int = 10, semantic_order: list[str] | None = None) -> dict[str, Any]:
    """Produce every table and figure for a finished run; returns paths + headline numbers."""
    run_dir = Path(run_dir)
    mutants, checks, rows = load_run(run_dir)
    report = run_dir / "report"
    t1 = table1(mutants, checks, semantic_order)
    t2 = table2(checks)
    t3 = table3(rows, mutants, checks, top_k=top_k)
    written = {
        "table1": write_table(t1, report, "table1_how_often_tests_lie", "Table 1. How often do tests lie? Silent test escapes by fault class"),
        "table2": write_table(t2, report, "table2_detection_vs_cost", "Table 2. Detection rate vs. cost per check and per detected fault"),
        "table3": write_table(t3, report, "table3_case_studies", "Table 3. Real divergences: existing tests passed, differential fuzzing caught"),
    }
    fig_lying_rate(t1, report / "fig_lying_rate_by_category.png")
    fig_detection_vs_cost(t2, report / "fig_detection_vs_cost.png")
    overall = t1.iloc[0].to_dict()
    summary = {"run_id": run_dir.name, "headline": overall, "files": written}
    (report / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8")
    return summary
