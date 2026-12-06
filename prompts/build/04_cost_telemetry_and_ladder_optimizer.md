# Build Prompt 04: Cost Telemetry, "How Often Do Tests Lie?" Analytics & Ladder Optimizer

## Objective
Build the cost-accounting telemetry and analysis pipeline (`src/analysis/`) to quantify **detection rate vs. cost per check**, answer **"How often do tests lie?"**, and synthesize the Pareto-optimal **Verification Ladder Policy** (`ladder_policy.json`) for integration into Idea 1's migration harness.

## Requirements

1. **Granular Verification Cost Telemetry (`src/analysis/cost_tracker.py`)**:
   - Record exact resource consumption for every check invocation (`runs/{run_id}/verification_telemetry.jsonl`):
     - `mutant_id`, `repo_name`, `fault_category`, `verifier_name`, `budget_tier`
     - `caught` (`bool`), `inputs_to_catch` (`int | None`)
     - `wall_clock_ms`, `cpu_user_ms`, `cpu_sys_ms`, `peak_rss_mb`
     - `amortized_llm_tokens` & `amortized_llm_usd` (for one-time per-utility fuzz grammar or Kani harness generation, amortized across checks on that utility)
     - `total_check_usd`: computed from configurable CPU-second price (`configs/verifier_experiment_config.yaml`) + amortized LLM cost.

2. **Core Research Analysis & Publication Tables (`src/analysis/analyze_study.py`)**:
   Generate CSV + Markdown/LaTeX tables answering all core research questions:
   - **Table 1 — "How Often Do Tests Lie?" (Overall & By Fault Category):**
     - Total injected semantic faults vs. faults caught by Existing Tests vs. **Silent Escapes (Test-Lying Rate %)**.
     - Breakdown by fault class (`cargo-mutants` arithmetic/boundary vs. `utf8_lossy_coercion`, `integer_overflow_or_sign_cast`, `c_string_nul_and_slice_bounds`, `exit_code_or_error_swallowing`, `state_or_flag_reset_omission`).
   - **Table 2 — Detection Rate vs. Cost per Check & Cost per Detection:**
     - Compare Existing Tests, Black-Box CLI Diff Fuzzing (`50`, `250`, `1k`, `5k` inputs), and Kani Symbolic Checking on:
       - Marginal Recall on Test-Escaping Mutants (how many lying-test bugs each tier rescues).
       - Mean Wall-Clock Latency (ms) per check.
       - Cost per Check ($) and **Cost per Detected Fault ($/kill)**.
   - **Table 3 — Case Studies of Real Divergences:**
     - Automatically extract the top concrete counterexample inputs (e.g., non-UTF-8 byte sequences or boundary flags) where existing tests passed 100% yet byte-exact CLI differential fuzzing caught the semantic divergence.

3. **Pareto-Optimal Verification Ladder Synthesizer (`src/analysis/ladder_optimizer.py`)**:
   - Formulate check ordering as a sequential cascade optimization problem: given ordered stages `[S_1, S_2, ..., S_m]`, compute expected total verification cost `E[Cost] = c_1 + (1 - p_1)*c_2 + ...` and cumulative fault detection rate `P(Catch)`.
   - Output `artifacts/ladder_policy.json` containing the optimal ordered verification stages, exact timeout/input budgets, and expected marginal recall per millisecond—ready to be loaded directly by the Budget-Aware C-to-Rust Migration Harness (Idea 1) to gate Tier-2 LLM escalation.
