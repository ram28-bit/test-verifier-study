"""``tlv`` - command-line entry point for the whole study pipeline.

    tlv doctor                      which external tools are available?
    tlv baseline                    build corpus, keep only test-passing translations
    tlv inject                      generate the labelled fault corpus
    tlv evaluate --run-id R         run every mutant through the verification ladder
    tlv analyze  --run-id R         Tables 1-3 + figures
    tlv optimize --run-id R         artifacts/ladder_policy.json
    tlv kani-harness U FILE FN      (LLM) generate a Kani harness for one function
"""

from __future__ import annotations

import argparse
import logging
import shutil
import subprocess
import sys
from pathlib import Path

from .config import ConfigError, ExperimentConfig, load_config
from .dataset import ToolMissingError

DEFAULT_CONFIG = "configs/verifier_experiment_config.yaml"


def _tool_line(name: str, cmd: list[str]) -> tuple[bool, str]:
    exe = shutil.which(cmd[0])
    if exe is None:
        return False, "not found"
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        text = (out.stdout or out.stderr).strip().splitlines()
        return out.returncode == 0, text[0] if text else exe
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def cmd_doctor(cfg: ExperimentConfig, args) -> int:
    checks = [
        ("C compiler (reference binaries)", [cfg.benchmark.c_compiler, "--version"], True),
        ("make", ["make", "--version"], False),
        ("patch (apply mutant diffs)", ["patch", "--version"], True),
        ("cargo", ["cargo", "--version"], True),
        ("rustc", ["rustc", "--version"], True),
        ("cargo-mutants (Prompt 02)", ["cargo", "mutants", "--version"], False),
        ("cargo-llvm-cov (coverage filter)", ["cargo", "llvm-cov", "--version"], False),
        ("cargo-kani (Tier 3, optional)", ["cargo", "kani", "--version"], False),
    ]
    missing_required = 0
    print(f"python {sys.version.split()[0]}  |  project root: {cfg.root}")
    for label, cmd, required in checks:
        ok, info = _tool_line(label, cmd)
        mark = "ok " if ok else ("MISSING" if required else "absent")
        print(f"  [{mark:7}] {label}: {info}")
        if required and not ok:
            missing_required += 1
    try:
        import anthropic  # noqa: F401

        print("  [ok     ] anthropic SDK (optional LLM features)")
    except ImportError:
        print("  [absent ] anthropic SDK (optional; pip install '.[llm]')")
    data = cfg.resolve(cfg.benchmark.data_dir)
    print(f"  benchmark data dir {data}: {'found' if data.is_dir() else 'NOT FOUND'}")
    return 1 if missing_required else 0


def cmd_baseline(cfg: ExperimentConfig, args) -> int:
    from .filter_corpus import build_baseline_manifest, save_manifest

    def progress(name, result):
        status = "ACCEPT" if hasattr(result, "c_bin") else f"reject ({result.reason})"
        print(f"  {name}: {status}")

    manifest = build_baseline_manifest(cfg, only=args.only, run_cargo_tests=not args.skip_cargo_test, progress=progress)
    path = save_manifest(manifest, cfg.resolve(cfg.paths.baseline_manifest))
    print(f"{len(manifest.accepted)} accepted, {len(manifest.rejected)} rejected -> {path}")
    return 0


def _llm_client(cfg: ExperimentConfig):
    from .llm import AnthropicClient

    return AnthropicClient(cfg.cost_model.llm_seed_gen_model)


def cmd_inject(cfg: ExperimentConfig, args) -> int:
    from fault_injection.corpus_builder import CorpusBuilder

    from .filter_corpus import load_manifest
    from .llm import LlmLedger

    manifest = load_manifest(cfg.resolve(cfg.paths.baseline_manifest))
    ledger = LlmLedger()
    builder = CorpusBuilder(
        cfg, llm=_llm_client(cfg) if args.llm_per_category else None, ledger=ledger, llm_per_category=args.llm_per_category
    )

    def progress(name, rep):
        print(f"  {name}: kept {rep.kept} (candidates {rep.candidates}, uncovered {rep.dropped_uncovered}, "
              f"patch-failed {rep.dropped_patch_failed}, not-compiling {rep.dropped_not_compiling})")
        for note in rep.notes:
            print(f"      note: {note}")

    out = cfg.resolve(cfg.paths.mutants_dir)
    reports = builder.build_all(manifest.accepted, out, only=args.only, progress=progress)
    print(f"{sum(r.kept for r in reports.values())} mutants written under {out}")
    return 0


def cmd_evaluate(cfg: ExperimentConfig, args) -> int:
    from verifiers.run_ladder_eval import run_study

    run_dir = run_study(cfg, args.run_id, only=args.only, max_mutants_per_repo=args.max_mutants, jobs=args.jobs,
                        llm=_llm_client(cfg) if args.llm else None)
    print(f"results in {run_dir}")
    return 0


def cmd_analyze(cfg: ExperimentConfig, args) -> int:
    from analysis.analyze_study import analyze_run, df_to_markdown, load_run, table1

    run_dir = cfg.resolve(cfg.paths.runs_dir) / args.run_id
    summary = analyze_run(run_dir, top_k=args.top_k, semantic_order=cfg.fault_injection.semantic_categories)
    mutants, checks, _ = load_run(run_dir)
    print(df_to_markdown(table1(mutants, checks, cfg.fault_injection.semantic_categories)))
    print(f"report written to {run_dir / 'report'}")
    return 0 if summary else 1


def cmd_optimize(cfg: ExperimentConfig, args) -> int:
    from analysis.analyze_study import load_run
    from analysis.ladder_optimizer import optimize, write_policy

    run_dir = cfg.resolve(cfg.paths.runs_dir) / args.run_id
    _, checks, _ = load_run(run_dir)
    policy = optimize(checks, cfg.ladder_optimizer)
    out = Path(args.output) if args.output else cfg.resolve(cfg.paths.artifacts_dir) / "ladder_policy.json"
    write_policy(policy, out, run_id=args.run_id)
    rec = policy["recommended_ladder"]
    print(f"recommended ladder: {' -> '.join(rec['stages'])}")
    print(f"  recall(detectable)={rec['p_catch_detectable']:.3f}  E[cost]=${rec['expected_total_usd']:.3e}  E[wall]={rec['expected_total_wall_ms']:.1f} ms")
    print(f"policy written to {out}")
    return 0


def cmd_kani_harness(cfg: ExperimentConfig, args) -> int:
    from fault_injection.rust_source import SourceView
    from fault_injection.semantic_mutator import c_function_source
    from verifiers.symbolic_kani import generate_harness

    from .filter_corpus import load_manifest
    from .llm import LlmLedger, PromptTemplate

    manifest = load_manifest(cfg.resolve(cfg.paths.baseline_manifest))
    entry = next((e for e in manifest.accepted if e.name == args.utility), None)
    if entry is None:
        print(f"utility {args.utility!r} is not in the baseline manifest", file=sys.stderr)
        return 1
    text = (Path(entry.rust_crate) / args.file).read_text(encoding="utf-8")
    view = SourceView(text)
    span = next((f for f in view.functions if f.name == args.function), None)
    if span is None:
        print(f"function {args.function!r} not found in {args.file}", file=sys.stderr)
        return 1
    start = text.rfind("\n", 0, text.index(f"fn {args.function}")) + 1
    ledger = LlmLedger()
    harness = generate_harness(
        _llm_client(cfg), PromptTemplate.load(cfg.resolve(cfg.paths.prompts_dir) / "kani_symbolic_harness_gen.txt"),
        utility=args.utility, target_file=args.file, target_functions=[args.function],
        reference_c_source=c_function_source(entry.c_src, args.function),
        candidate_rust_function=text[start : span.body_end + 1], unwind_bound=cfg.verifiers.tier3_symbolic_kani.unwind_bound,
        harness_dir=cfg.resolve(cfg.paths.kani_harness_dir), ledger=ledger,
    )
    ledger.save(cfg.resolve(cfg.paths.cache_dir) / "kani_ledger" / f"{args.utility}.json")
    print(f"harness for {harness.utility} saved under {cfg.resolve(cfg.paths.kani_harness_dir)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tlv", description="How Often Do Tests Lie? C-to-Rust verifier study")
    p.add_argument("--config", default=DEFAULT_CONFIG, help=f"experiment config (default: {DEFAULT_CONFIG})")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="report which external tools are available").set_defaults(func=cmd_doctor)

    s = sub.add_parser("baseline", help="build binaries and keep only test-passing translations")
    s.add_argument("--only", nargs="*", help="restrict to these utilities")
    s.add_argument("--skip-cargo-test", action="store_true", help="do not run `cargo test` (faster; weaker filter)")
    s.set_defaults(func=cmd_baseline)

    s = sub.add_parser("inject", help="generate the labelled fault corpus")
    s.add_argument("--only", nargs="*")
    s.add_argument("--llm-per-category", type=int, default=0, help="extra LLM-injected faults per category (needs API key)")
    s.set_defaults(func=cmd_inject)

    s = sub.add_parser("evaluate", help="run every mutant through all verification tiers")
    s.add_argument("--run-id", required=True)
    s.add_argument("--only", nargs="*")
    s.add_argument("--max-mutants", type=int, help="cap mutants per utility (smoke runs)")
    s.add_argument("--jobs", type=int, default=1, help="parallel utilities; >1 adds timing noise")
    s.add_argument("--llm", action="store_true", help="generate fuzz seeds with an LLM (needs API key)")
    s.set_defaults(func=cmd_evaluate)

    s = sub.add_parser("analyze", help="produce Tables 1-3 and figures")
    s.add_argument("--run-id", required=True)
    s.add_argument("--top-k", type=int, default=10)
    s.set_defaults(func=cmd_analyze)

    s = sub.add_parser("optimize", help="synthesise artifacts/ladder_policy.json")
    s.add_argument("--run-id", required=True)
    s.add_argument("--output")
    s.set_defaults(func=cmd_optimize)

    s = sub.add_parser("kani-harness", help="LLM-generate a Kani harness for one function")
    s.add_argument("utility")
    s.add_argument("file", help="crate-relative source file, e.g. src/main.rs")
    s.add_argument("function")
    s.set_defaults(func=cmd_kani_harness)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        cfg = load_config(args.config)
        return args.func(cfg, args)
    except (ConfigError, ToolMissingError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
