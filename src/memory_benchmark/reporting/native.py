"""独立 Benchmark 原生评测报告生成（保留原生题型分布、官方指标与黑盒效率）。"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from memory_benchmark.core import ConfigurationError, UnifiedCapability, load_suite_config
from memory_benchmark.runners.evaluation import (
    _build_event_ordering_summary,
    calculate_score_statistics,
)
from memory_benchmark.storage import ExperimentPaths, atomic_write_json, read_jsonl

_DEFAULT_SCOPE_NOTES: dict[str, str] = {
    "locomo": "Independent LoCoMo evaluation retains categories 1-4 (excluding category 5 adversarial without gold answer).",
    "longmemeval": "Independent LongMemEval evaluation includes all native question types including _abs abstention.",
    "beam": "Independent BEAM evaluation scores all 10 probing abilities via per-rubric LLM judging (0/0.5/1.0 mean) and reports align-based event_ordering metrics separately.",
    "membench": "Independent MemBench evaluation scores all 11 multiple-choice question_types via ExactMatch (0 / 1).",
    "halumem": "Independent HaluMem evaluation covers QA-only interleaved streaming protocol; non-QA upstream tasks are outside scope.",
}


def build_native_report(
    run_dir: str | Path,
    metric_name: str | None = None,
    *,
    project_root: str | Path = ".",
    write_file: bool = True,
) -> dict[str, Any]:
    """基于单次实验产物生成独立原生评测报告，不因无法映射六类而丢题。"""
    paths = ExperimentPaths.create(run_dir)
    if not paths.manifest_path.is_file():
        raise ConfigurationError(f"manifest.json is missing: {paths.manifest_path}")
    manifest = json.loads(paths.manifest_path.read_text(encoding="utf-8"))
    benchmark_name = str(manifest.get("benchmark_name") or "").strip().lower()
    if not benchmark_name:
        raise ConfigurationError(f"manifest.json missing benchmark_name: {paths.manifest_path}")

    resolved_metric = _resolve_metric_name(paths, manifest, benchmark_name, metric_name)
    eval_summary_path = paths.metric_summary_path(resolved_metric)
    eval_scores_path = paths.metric_scores_path(resolved_metric)
    if not eval_summary_path.is_file() or not eval_scores_path.is_file():
        raise ConfigurationError(
            f"Evaluation artifacts for metric '{resolved_metric}' missing in {paths.run_dir}"
        )

    eval_summary = json.loads(eval_summary_path.read_text(encoding="utf-8"))
    score_records = read_jsonl(eval_scores_path)
    public_rows = read_jsonl(paths.public_questions_path) if paths.public_questions_path.is_file() else []
    pred_rows = read_jsonl(paths.method_predictions_path) if paths.method_predictions_path.is_file() else []
    pred_summary = (
        json.loads(paths.summary_path.read_text(encoding="utf-8"))
        if paths.summary_path.is_file()
        else {}
    )

    stats = calculate_score_statistics(score_records)
    native_breakdown = list(eval_summary.get("category_breakdown") or [])
    if not native_breakdown:
        native_breakdown = _compute_native_breakdown(score_records)

    scope_note = _scope_note_for(benchmark_name, project_root)
    is_smoke = bool(manifest.get("is_smoke"))
    is_mock = bool(manifest.get("is_mock"))
    truncated = bool(manifest.get("dataset_was_truncated"))
    incomplete = (
        manifest.get("status") != "completed"
        or int(manifest.get("failed_conversations") or 0) > 0
        or int(stats["missing_prediction_count"]) > 0
    )
    eo_summary = eval_summary.get("event_ordering_metrics") or _build_event_ordering_summary(score_records)
    eo_error_count = int((eo_summary or {}).get("error_count") or 0) if isinstance(eo_summary, dict) else 0
    provisional = bool(
        stats["provisional"]
        or incomplete
        or is_smoke
        or is_mock
        or truncated
        or eo_error_count > 0
    )

    scores: dict[str, Any] = {
        "overall_score": stats["overall_score"],
        "conditional_score": stats["conditional_score"],
        "correct_count": stats["correct_count"],
        "partial_count": stats["partial_count"],
        "wrong_count": stats["wrong_count"],
    }
    if benchmark_name == "longmemeval":
        # LongMemEval 官方脚本同时计算按任务类型等权的 task_averaged_score 与 abstention 子集准确率
        cat_means = [
            float(item["overall_score"])
            for item in native_breakdown
            if item.get("overall_score") is not None
        ]
        scores["task_averaged_score"] = (sum(cat_means) / len(cat_means)) if cat_means else None
        abs_records = [
            r
            for r in score_records
            if str(r.get("question_id") or "").endswith("_abs")
            or str(r.get("category") or "").endswith("_abs")
            or r.get("capability") == UnifiedCapability.ABSTENTION.value
        ]
        if abs_records:
            scores["abstention_accuracy"] = calculate_score_statistics(abs_records)["overall_score"]

    if isinstance(eo_summary, dict):
        scores["event_ordering_metrics"] = eo_summary

    efficiency = dict(pred_summary.get("efficiency_metrics") or {})
    answer_usage = _aggregate_answer_usage(pred_rows)
    if answer_usage:
        efficiency["answer_llm_usage"] = answer_usage

    question_counts: dict[str, Any] = {
        "expected_questions": manifest.get("expected_questions", len(public_rows) or len(score_records)),
        "completed_questions": manifest.get("completed_questions", len(pred_rows)),
        "scored_questions": stats["scored_questions"],
        "missing_prediction_count": stats["missing_prediction_count"],
        "undecidable_count": stats["undecidable_count"],
        "judge_error_count": stats["judge_error_count"],
        "completion_rate": eval_summary.get("completion_rate"),
        "scoring_coverage": stats["scoring_coverage"],
    }
    if isinstance(eo_summary, dict) or eo_error_count > 0:
        question_counts["event_ordering_error_count"] = eo_error_count

    report: dict[str, Any] = {
        "report_type": "native",
        "run_id": manifest.get("run_id") or paths.run_dir.name,
        "benchmark_name": benchmark_name,
        "benchmark_variant": manifest.get("benchmark_variant") or "default",
        "streaming": bool(manifest.get("streaming", False)),
        "metric_name": resolved_metric,
        "status": manifest.get("status"),
        "is_smoke": is_smoke,
        "is_mock": is_mock,
        "dataset_was_truncated": truncated,
        "provisional": provisional,
        "formal_eligible": not provisional,
        "official_scope_note": scope_note,
        "memory_server": dict(manifest.get("memory_server") or {}),
        "question_counts": question_counts,
        "scores": scores,
        "native_category_breakdown": native_breakdown,
        "efficiency_metrics": efficiency,
        "evaluation_protocol": eval_summary.get("evaluation_protocol") or {},
    }

    if write_file:
        atomic_write_json(paths.native_report_path(resolved_metric), report)
    return report


def _resolve_metric_name(
    paths: ExperimentPaths,
    manifest: dict[str, Any],
    benchmark_name: str,
    requested: str | None,
) -> str:
    if requested and requested.strip():
        return requested.strip().lower()
    bench_prof = (manifest.get("shared_protocol") or {}).get("benchmark_profile") or {}
    default_metrics = bench_prof.get("default_metrics") or []
    for cand in default_metrics:
        if paths.metric_summary_path(str(cand)).is_file():
            return str(cand)
    eval_stages = (manifest.get("stages") or {}).get("eval") or {}
    if isinstance(eval_stages, dict) and eval_stages:
        return sorted(eval_stages.keys())[0]
    summary_files = sorted(paths.summaries_dir.glob("summary.*.json"))
    if summary_files:
        return summary_files[0].name.removeprefix("summary.").removesuffix(".json")
    raise ConfigurationError(f"No evaluation summary found under {paths.summaries_dir} for benchmark '{benchmark_name}'")


def _compute_native_breakdown(score_records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in score_records:
        cat = str(rec.get("category") or "uncategorized")
        by_cat[cat].append(rec)
    rows: list[dict[str, Any]] = []
    for cat in sorted(by_cat):
        st = calculate_score_statistics(by_cat[cat])
        rows.append(
            {
                "category": cat,
                "question_count": st["total_questions"],
                "mean_score": st["overall_score"],
                "scored_questions": st["scored_questions"],
                "scoring_coverage": st["scoring_coverage"],
                "missing_prediction_count": st["missing_prediction_count"],
                "undecidable_count": st["undecidable_count"],
                "judge_error_count": st["judge_error_count"],
                "overall_score": st["overall_score"],
                "conditional_score": st["conditional_score"],
                "provisional": st["provisional"],
            }
        )
    return rows


def _scope_note_for(benchmark_name: str, project_root: str | Path) -> str:
    try:
        suite = load_suite_config(project_root)
        if benchmark_name in suite.benchmarks and suite.benchmarks[benchmark_name].scope_note:
            return suite.benchmarks[benchmark_name].scope_note
    except Exception:
        pass
    return _DEFAULT_SCOPE_NOTES.get(benchmark_name, "")


def _aggregate_answer_usage(pred_rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    measured = 0
    for row in pred_rows:
        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        usage = meta.get("answer_usage")
        if not isinstance(usage, dict):
            continue
        p = int(usage.get("prompt_tokens") or 0)
        c = int(usage.get("completion_tokens") or 0)
        t = int(usage.get("total_tokens") or (p + c))
        prompt_tokens += p
        completion_tokens += c
        total_tokens += t
        measured += 1
    if measured == 0:
        return None
    return {
        "measured_questions": measured,
        "total_prompt_tokens": prompt_tokens,
        "total_completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "mean_total_tokens": round(total_tokens / measured, 2),
    }


__all__ = ["build_native_report"]
