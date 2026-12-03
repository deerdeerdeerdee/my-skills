#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Aggregate eval run results into benchmark stats and deterministic auto_gate verdicts."""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_PRIMARY_ORDER = {"new_skill": 0, "with_skill": 1}
_BASELINE_ORDER = {"old_skill": 2, "without_skill": 3, "baseline": 4}


def calculate_stats(values: list[float]) -> dict[str, float]:
    """Calculate mean, stddev, min, max for a list of numeric values."""
    if not values:
        return {"mean": 0.0, "stddev": 0.0, "min": 0.0, "max": 0.0}

    n = len(values)
    mean = sum(values) / n
    if n > 1:
        variance = sum((x - mean) ** 2 for x in values) / (n - 1)
        stddev = math.sqrt(variance)
    else:
        stddev = 0.0

    return {
        "mean": round(mean, 4),
        "stddev": round(stddev, 4),
        "min": round(min(values), 4),
        "max": round(max(values), 4),
    }


def _order_configs(configs: list[str]) -> list[str]:
    """Ensure primary (new_skill/with_skill) precedes baseline (old_skill/without_skill)."""
    def _sort_key(name: str) -> tuple[int, str]:
        if name in _PRIMARY_ORDER:
            return (_PRIMARY_ORDER[name], name)
        if name in _BASELINE_ORDER:
            return (_BASELINE_ORDER[name], name)
        return (5, name)

    return sorted(configs, key=_sort_key)


def _load_critical_map(eval_dir: Path, run_dir: Path) -> dict[str, bool]:
    """Read optional critical flags from eval_metadata.json near the eval/run directory."""
    critical_map: dict[str, bool] = {}
    for cand in (run_dir / "eval_metadata.json", run_dir.parent / "eval_metadata.json", eval_dir / "eval_metadata.json"):
        if not cand.is_file():
            continue
        try:
            meta = json.loads(cand.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        for key in ("expectations", "assertions"):
            items = meta.get(key)
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    critical_map[item["text"]] = bool(item.get("critical", False))
        if critical_map:
            break
    return critical_map


def load_run_results(benchmark_dir: Path) -> tuple[dict[str, list[dict[str, Any]]], dict[int, str]]:
    """Load all grading.json run results under benchmark_dir."""
    runs_dir = benchmark_dir / "runs"
    if runs_dir.is_dir():
        search_dir = runs_dir
    elif list(benchmark_dir.glob("eval-*")):
        search_dir = benchmark_dir
    else:
        print(f"No eval directories found in {benchmark_dir} or {benchmark_dir / 'runs'}", file=sys.stderr)
        return {}, {}

    raw_results: dict[str, list[dict[str, Any]]] = {}
    eval_names: dict[int, str] = {}

    for eval_idx, eval_dir in enumerate(sorted(search_dir.glob("eval-*"))):
        if not eval_dir.is_dir():
            continue
        metadata_path = eval_dir / "eval_metadata.json"
        eval_name = eval_dir.name
        eval_id: Any = eval_idx
        if metadata_path.is_file():
            try:
                meta = json.loads(metadata_path.read_text(encoding="utf-8"))
                eval_id = meta.get("eval_id", eval_idx)
                if isinstance(meta.get("eval_name"), str) and meta["eval_name"].strip():
                    eval_name = meta["eval_name"].strip()
            except (json.JSONDecodeError, OSError):
                pass
        else:
            parts = eval_dir.name.split("-")
            if len(parts) > 1:
                try:
                    eval_id = int(parts[1])
                except ValueError:
                    eval_id = eval_idx
        eval_names[int(eval_id)] = eval_name

        for config_dir in sorted(eval_dir.iterdir()):
            if not config_dir.is_dir():
                continue
            run_dirs = sorted(config_dir.glob("run-*"))
            if not run_dirs:
                continue
            config = config_dir.name
            raw_results.setdefault(config, [])

            for run_dir in run_dirs:
                try:
                    run_number = int(run_dir.name.split("-")[1])
                except (IndexError, ValueError):
                    run_number = len(raw_results[config]) + 1

                grading_file = run_dir / "grading.json"
                if not grading_file.is_file():
                    print(f"Warning: grading.json not found in {run_dir}", file=sys.stderr)
                    continue

                try:
                    grading = json.loads(grading_file.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError) as exc:
                    print(f"Warning: Invalid JSON in {grading_file}: {exc}", file=sys.stderr)
                    continue

                summary = grading.get("summary", {})
                result: dict[str, Any] = {
                    "eval_id": int(eval_id),
                    "eval_name": eval_name,
                    "run_number": run_number,
                    "pass_rate": float(summary.get("pass_rate", 0.0)),
                    "passed": int(summary.get("passed", 0)),
                    "failed": int(summary.get("failed", 0)),
                    "total": int(summary.get("total", 0)),
                }

                timing = grading.get("timing", {})
                result["time_seconds"] = float(timing.get("total_duration_seconds", 0.0))
                timing_file = run_dir / "timing.json"
                if timing_file.is_file():
                    try:
                        timing_data = json.loads(timing_file.read_text(encoding="utf-8"))
                        if result["time_seconds"] == 0.0:
                            result["time_seconds"] = float(timing_data.get("total_duration_seconds", 0.0))
                        if timing_data.get("total_tokens"):
                            result["tokens"] = int(timing_data["total_tokens"])
                    except (json.JSONDecodeError, OSError, ValueError):
                        pass

                metrics = grading.get("execution_metrics", {})
                result["tool_calls"] = int(metrics.get("total_tool_calls", 0))
                if not result.get("tokens"):
                    result["tokens"] = int(metrics.get("output_chars", 0))
                result["errors"] = int(metrics.get("errors_encountered", 0))

                critical_map = _load_critical_map(eval_dir, run_dir)
                raw_expectations = grading.get("expectations", [])
                normalized_expectations: list[dict[str, Any]] = []
                for exp in raw_expectations:
                    if not isinstance(exp, dict):
                        continue
                    if "text" not in exp or "passed" not in exp:
                        print(
                            f"Warning: expectation in {grading_file} missing required fields (text, passed): {exp}",
                            file=sys.stderr,
                        )
                    text = str(exp.get("text", ""))
                    is_critical = bool(exp.get("critical", critical_map.get(text, False)))
                    item = dict(exp)
                    if is_critical:
                        item["critical"] = True
                    normalized_expectations.append(item)
                result["expectations"] = normalized_expectations

                notes_summary = grading.get("user_notes_summary", {})
                notes: list[str] = []
                if isinstance(notes_summary, dict):
                    for key in ("uncertainties", "needs_review", "workarounds"):
                        vals = notes_summary.get(key, [])
                        if isinstance(vals, list):
                            notes.extend(str(v) for v in vals)
                result["notes"] = notes

                raw_results[config].append(result)

    ordered: dict[str, list[dict[str, Any]]] = {}
    for cfg in _order_configs(list(raw_results.keys())):
        ordered[cfg] = raw_results[cfg]
    return ordered, eval_names


def aggregate_results(results: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Aggregate run results into summary statistics with primary before baseline."""
    run_summary: dict[str, Any] = {}
    configs = _order_configs(list(results.keys()))

    for config in configs:
        runs = results.get(config, [])
        if not runs:
            run_summary[config] = {
                "pass_rate": calculate_stats([]),
                "time_seconds": calculate_stats([]),
                "tokens": calculate_stats([]),
            }
            continue

        run_summary[config] = {
            "pass_rate": calculate_stats([float(r["pass_rate"]) for r in runs]),
            "time_seconds": calculate_stats([float(r["time_seconds"]) for r in runs]),
            "tokens": calculate_stats([float(r.get("tokens", 0)) for r in runs]),
        }

    primary = run_summary.get(configs[0], {}) if len(configs) >= 1 else {}
    baseline = run_summary.get(configs[1], {}) if len(configs) >= 2 else {}

    delta_pass_rate = primary.get("pass_rate", {}).get("mean", 0.0) - baseline.get("pass_rate", {}).get("mean", 0.0)
    delta_time = primary.get("time_seconds", {}).get("mean", 0.0) - baseline.get("time_seconds", {}).get("mean", 0.0)
    delta_tokens = primary.get("tokens", {}).get("mean", 0.0) - baseline.get("tokens", {}).get("mean", 0.0)

    run_summary["delta"] = {
        "pass_rate": f"{delta_pass_rate:+.2f}",
        "time_seconds": f"{delta_time:+.1f}",
        "tokens": f"{delta_tokens:+.0f}",
    }
    return run_summary


def evaluate_auto_gate(
    results: dict[str, list[dict[str, Any]]],
    run_summary: dict[str, Any],
    *,
    iteration: int = 1,
    max_retries: int = 2,
    min_pass_rate: float = 0.90,
    max_token_ratio: float = 1.50,
    min_gain_override: float = 0.20,
    force_escalate_reason: str = "",
) -> dict[str, Any]:
    """Compute deterministic AUTO_PASS / AUTO_RETRY / ESCALATE_TO_HUMAN verdict."""
    configs = _order_configs(list(results.keys()))
    primary_cfg = configs[0] if configs else None
    baseline_cfg = configs[1] if len(configs) >= 2 else None

    primary_runs = results.get(primary_cfg, []) if primary_cfg else []
    baseline_runs = results.get(baseline_cfg, []) if baseline_cfg else []

    primary_pr = float(run_summary.get(primary_cfg, {}).get("pass_rate", {}).get("mean", 0.0)) if primary_cfg else 0.0
    baseline_pr = (
        float(run_summary.get(baseline_cfg, {}).get("pass_rate", {}).get("mean", 0.0))
        if baseline_cfg and baseline_runs
        else None
    )
    pass_rate_delta = round(primary_pr - baseline_pr, 4) if baseline_pr is not None else 0.0

    # Per-eval regression check
    regressed_evals: list[int] = []
    if primary_runs and baseline_runs:
        prim_by_eval: dict[int, list[float]] = {}
        base_by_eval: dict[int, list[float]] = {}
        for r in primary_runs:
            prim_by_eval.setdefault(int(r["eval_id"]), []).append(float(r["pass_rate"]))
        for r in baseline_runs:
            base_by_eval.setdefault(int(r["eval_id"]), []).append(float(r["pass_rate"]))
        for eid in sorted(set(prim_by_eval) & set(base_by_eval)):
            p_mean = sum(prim_by_eval[eid]) / len(prim_by_eval[eid])
            b_mean = sum(base_by_eval[eid]) / len(base_by_eval[eid])
            if p_mean < b_mean - 1e-9:
                regressed_evals.append(eid)

    # Critical assertion check across primary runs
    critical_total = 0
    critical_passed = 0
    for r in primary_runs:
        for exp in r.get("expectations", []):
            if exp.get("critical"):
                critical_total += 1
                if exp.get("passed"):
                    critical_passed += 1

    # Token ratio check
    primary_tok = float(run_summary.get(primary_cfg, {}).get("tokens", {}).get("mean", 0.0)) if primary_cfg else 0.0
    baseline_tok = (
        float(run_summary.get(baseline_cfg, {}).get("tokens", {}).get("mean", 0.0))
        if baseline_cfg and baseline_runs
        else 0.0
    )
    token_ratio: float | None = None
    if baseline_tok > 0 and primary_tok > 0:
        token_ratio = round(primary_tok / baseline_tok, 4)

    fail_reasons: list[str] = []
    if not primary_runs:
        fail_reasons.append("No primary configuration runs found.")
    if baseline_pr is not None and primary_pr < baseline_pr - 1e-9:
        fail_reasons.append(f"Primary pass rate ({primary_pr:.2f}) is below baseline ({baseline_pr:.2f}).")
    if primary_pr < min_pass_rate - 1e-9:
        fail_reasons.append(f"Primary pass rate ({primary_pr:.2f}) is below threshold ({min_pass_rate:.2f}).")
    if critical_total > 0 and critical_passed < critical_total:
        fail_reasons.append(f"Critical assertions failed ({critical_passed}/{critical_total} passed).")
    if regressed_evals:
        fail_reasons.append(f"Per-eval regressions detected in eval(s): {regressed_evals}.")
    if token_ratio is not None and token_ratio > max_token_ratio + 1e-9:
        if baseline_pr is None or pass_rate_delta < min_gain_override - 1e-9:
            fail_reasons.append(
                f"Token ratio ({token_ratio:.2f}x) exceeds {max_token_ratio:.2f}x without >= {min_gain_override:+.2f} pass-rate gain."
            )

    forced = force_escalate_reason.strip()
    if forced:
        verdict = "ESCALATE_TO_HUMAN"
        reasons = [f"Forced escalation: {forced}", *fail_reasons]
    elif not fail_reasons:
        verdict = "AUTO_PASS"
        reasons = ["All auto-gate criteria satisfied."]
    elif regressed_evals or iteration >= max_retries or not primary_runs:
        verdict = "ESCALATE_TO_HUMAN"
        reasons = list(fail_reasons)
        if iteration >= max_retries and not regressed_evals:
            reasons.append(f"Reached max auto-retry limit ({iteration}/{max_retries}).")
    else:
        verdict = "AUTO_RETRY"
        reasons = list(fail_reasons)

    return {
        "verdict": verdict,
        "iteration": iteration,
        "max_retries": max_retries,
        "primary_config": primary_cfg,
        "baseline_config": baseline_cfg,
        "thresholds": {
            "min_pass_rate": min_pass_rate,
            "max_token_ratio": max_token_ratio,
            "min_gain_override": min_gain_override,
        },
        "metrics": {
            "primary_pass_rate": round(primary_pr, 4),
            "baseline_pass_rate": round(baseline_pr, 4) if baseline_pr is not None else None,
            "pass_rate_delta": pass_rate_delta,
            "critical_total": critical_total,
            "critical_passed": critical_passed,
            "regressions": len(regressed_evals),
            "regressed_evals": regressed_evals,
            "token_ratio": token_ratio,
        },
        "reasons": reasons,
    }


def _infer_runs_per_config(results: dict[str, list[dict[str, Any]]]) -> int:
    counts: list[int] = []
    for runs in results.values():
        per_eval: dict[int, int] = {}
        for r in runs:
            eid = int(r["eval_id"])
            per_eval[eid] = per_eval.get(eid, 0) + 1
        counts.extend(per_eval.values())
    return max(counts) if counts else 0


def generate_benchmark(
    benchmark_dir: Path,
    skill_name: str = "",
    skill_path: str = "",
    *,
    iteration: int = 1,
    max_retries: int = 2,
    min_pass_rate: float = 0.90,
    max_token_ratio: float = 1.50,
    min_gain_override: float = 0.20,
    force_escalate_reason: str = "",
) -> dict[str, Any]:
    """Generate complete benchmark.json payload with auto_gate verdict."""
    results, _ = load_run_results(benchmark_dir)
    run_summary = aggregate_results(results)
    auto_gate = evaluate_auto_gate(
        results,
        run_summary,
        iteration=iteration,
        max_retries=max_retries,
        min_pass_rate=min_pass_rate,
        max_token_ratio=max_token_ratio,
        min_gain_override=min_gain_override,
        force_escalate_reason=force_escalate_reason,
    )

    runs: list[dict[str, Any]] = []
    for config, cfg_runs in results.items():
        for r in cfg_runs:
            runs.append({
                "eval_id": r["eval_id"],
                "eval_name": r["eval_name"],
                "configuration": config,
                "run_number": r["run_number"],
                "result": {
                    "pass_rate": r["pass_rate"],
                    "passed": r["passed"],
                    "failed": r["failed"],
                    "total": r["total"],
                    "time_seconds": r["time_seconds"],
                    "tokens": r.get("tokens", 0),
                    "tool_calls": r.get("tool_calls", 0),
                    "errors": r.get("errors", 0),
                },
                "expectations": r["expectations"],
                "notes": r["notes"],
            })

    eval_ids = sorted({r["eval_id"] for cfg_runs in results.values() for r in cfg_runs})
    return {
        "metadata": {
            "skill_name": skill_name or "<skill-name>",
            "skill_path": skill_path or "<path/to/skill>",
            "executor_model": "<model-name>",
            "analyzer_model": "<model-name>",
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "evals_run": eval_ids,
            "runs_per_configuration": _infer_runs_per_config(results),
            "iteration": iteration,
        },
        "runs": runs,
        "run_summary": run_summary,
        "auto_gate": auto_gate,
        "notes": [],
    }


def generate_markdown(benchmark: dict[str, Any]) -> str:
    """Render concise Markdown summary including auto_gate verdict."""
    metadata = benchmark["metadata"]
    run_summary = benchmark["run_summary"]
    auto_gate = benchmark.get("auto_gate", {})

    configs = [k for k in run_summary if k != "delta"]
    config_a = configs[0] if len(configs) >= 1 else "config_a"
    config_b = configs[1] if len(configs) >= 2 else "config_b"
    label_a = config_a.replace("_", " ").title()
    label_b = config_b.replace("_", " ").title()

    lines = [
        f"# Skill Benchmark: {metadata['skill_name']}",
        "",
        f"**Model**: {metadata['executor_model']}",
        f"**Date**: {metadata['timestamp']}",
        f"**Evals**: {', '.join(map(str, metadata['evals_run']))} ({metadata['runs_per_configuration']} runs each per configuration)",
        "",
        "## Summary",
        "",
        f"| Metric | {label_a} | {label_b} | Delta |",
        "|--------|------------|---------------|-------|",
    ]

    a_sum = run_summary.get(config_a, {})
    b_sum = run_summary.get(config_b, {})
    delta = run_summary.get("delta", {})

    a_pr = a_sum.get("pass_rate", {})
    b_pr = b_sum.get("pass_rate", {})
    lines.append(
        f"| Pass Rate | {a_pr.get('mean', 0)*100:.0f}% ± {a_pr.get('stddev', 0)*100:.0f}% | "
        f"{b_pr.get('mean', 0)*100:.0f}% ± {b_pr.get('stddev', 0)*100:.0f}% | {delta.get('pass_rate', '—')} |"
    )

    a_time = a_sum.get("time_seconds", {})
    b_time = b_sum.get("time_seconds", {})
    lines.append(
        f"| Time | {a_time.get('mean', 0):.1f}s ± {a_time.get('stddev', 0):.1f}s | "
        f"{b_time.get('mean', 0):.1f}s ± {b_time.get('stddev', 0):.1f}s | {delta.get('time_seconds', '—')}s |"
    )

    a_tok = a_sum.get("tokens", {})
    b_tok = b_sum.get("tokens", {})
    lines.append(
        f"| Tokens | {a_tok.get('mean', 0):.0f} ± {a_tok.get('stddev', 0):.0f} | "
        f"{b_tok.get('mean', 0):.0f} ± {b_tok.get('stddev', 0):.0f} | {delta.get('tokens', '—')} |"
    )

    if auto_gate:
        gm = auto_gate.get("metrics", {})
        lines.extend([
            "",
            "## Auto Gate",
            "",
            f"- **Verdict**: `{auto_gate.get('verdict', 'UNKNOWN')}` (iteration {auto_gate.get('iteration', 1)}/{auto_gate.get('max_retries', 2)})",
            f"- **Critical Assertions**: {gm.get('critical_passed', 0)}/{gm.get('critical_total', 0)} | **Regressions**: {gm.get('regressions', 0)}",
        ])
        for reason in auto_gate.get("reasons", []):
            lines.append(f"- {reason}")

    if benchmark.get("notes"):
        lines.extend(["", "## Notes", ""])
        for note in benchmark["notes"]:
            lines.append(f"- {note}")

    return "\n".join(lines) + "\n"


def _append_history(history_path: Path, benchmark: dict[str, Any]) -> None:
    gate = benchmark.get("auto_gate", {})
    gm = gate.get("metrics", {})
    delta = benchmark.get("run_summary", {}).get("delta", {})
    record = {
        "timestamp": benchmark["metadata"]["timestamp"],
        "skill_name": benchmark["metadata"]["skill_name"],
        "iteration": gate.get("iteration", 1),
        "verdict": gate.get("verdict", "UNKNOWN"),
        "primary_pass_rate": gm.get("primary_pass_rate", 0.0),
        "baseline_pass_rate": gm.get("baseline_pass_rate"),
        "delta": delta.get("pass_rate", "—"),
        "regressions": gm.get("regressions", 0),
    }
    history_path.parent.mkdir(parents=True, exist_ok=True)
    with history_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _cleanup_heavy_artifacts(benchmark_dir: Path) -> list[str]:
    removed: list[str] = []
    for sub in sorted(benchmark_dir.rglob("outputs")):
        if sub.is_dir():
            shutil.rmtree(sub, ignore_errors=True)
            removed.append(str(sub))
    for tr in sorted(benchmark_dir.rglob("transcript.md")):
        if tr.is_file():
            tr.unlink(missing_ok=True)
            removed.append(str(tr))
    snapshot = benchmark_dir.parent / "skill-snapshot"
    if snapshot.is_dir():
        shutil.rmtree(snapshot, ignore_errors=True)
        removed.append(str(snapshot))
    return removed


def main() -> None:
    parser = argparse.ArgumentParser(description="Aggregate benchmark runs and evaluate auto_gate")
    parser.add_argument("benchmark_dir", type=Path, help="Path to iteration directory (e.g. iteration-1)")
    parser.add_argument("--skill-name", default="", help="Name of the skill being benchmarked")
    parser.add_argument("--skill-path", default="", help="Path to the skill being benchmarked")
    parser.add_argument("--output", "-o", type=Path, help="Output path for benchmark.json")
    parser.add_argument("--iteration", type=int, default=1, help="Current iteration number (default: 1)")
    parser.add_argument("--max-retries", type=int, default=2, help="Max auto-retry rounds before escalating (default: 2)")
    parser.add_argument("--min-pass-rate", type=float, default=0.90, help="Minimum primary pass rate (default: 0.90)")
    parser.add_argument("--max-token-ratio", type=float, default=1.50, help="Max allowed token ratio vs baseline (default: 1.50)")
    parser.add_argument("--min-gain-override", type=float, default=0.20, help="Pass-rate gain overriding token ratio check (default: 0.20)")
    parser.add_argument("--force-escalate-reason", default="", help="Force ESCALATE_TO_HUMAN with reason (e.g. L2 release)")
    parser.add_argument("--append-history", type=Path, default=None, help="Append compact JSONL run summary to history file")
    parser.add_argument("--cleanup-on-pass", action="store_true", help="Remove heavy outputs/transcripts/snapshot on AUTO_PASS")
    args = parser.parse_args()

    benchmark_dir = args.benchmark_dir.resolve()
    if not benchmark_dir.is_dir():
        print(f"Directory not found: {benchmark_dir}", file=sys.stderr)
        sys.exit(1)

    benchmark = generate_benchmark(
        benchmark_dir,
        args.skill_name,
        args.skill_path,
        iteration=args.iteration,
        max_retries=args.max_retries,
        min_pass_rate=args.min_pass_rate,
        max_token_ratio=args.max_token_ratio,
        min_gain_override=args.min_gain_override,
        force_escalate_reason=args.force_escalate_reason,
    )

    output_json = (args.output or (benchmark_dir / "benchmark.json")).resolve()
    output_md = output_json.with_suffix(".md")
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(json.dumps(benchmark, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    output_md.write_text(generate_markdown(benchmark), encoding="utf-8")

    if args.append_history:
        _append_history(args.append_history.resolve(), benchmark)

    if args.cleanup_on_pass and benchmark["auto_gate"]["verdict"] == "AUTO_PASS":
        _cleanup_heavy_artifacts(benchmark_dir)

    print(f"Generated: {output_json}")
    print(f"Generated: {output_md}")
    run_summary = benchmark["run_summary"]
    configs = [k for k in run_summary if k != "delta"]
    delta = run_summary.get("delta", {})
    print("\nSummary:")
    for config in configs:
        pr = run_summary[config]["pass_rate"]["mean"]
        print(f"  {config.replace('_', ' ').title()}: {pr*100:.1f}% pass rate")
    print(f"  Delta: {delta.get('pass_rate', '—')}")
    print(f"  Auto Gate: {benchmark['auto_gate']['verdict']}")


if __name__ == "__main__":
    main()
