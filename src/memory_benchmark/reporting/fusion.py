"""跨五基准 6 类能力融合聚合报告 (Micro-Average over Mapped Questions)。

硬性不变量：
1. 融合统计基于显式选定的单次实验目录，绝不自动搜索或猜测历史产物；
2. 正式报告拒绝 smoke、mock、subset、未完成、含未裁决/异常或配置/版本/协议不兼容输入；
3. 主分与每类能力分均严格采用全题池逐题等权 (micro average)，绝不把五套均值简单再算术平均。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from memory_benchmark.core import (
    AppConfig,
    ConfigurationError,
    SuiteConfig,
    UnifiedCapability,
    load_app_config,
    load_suite_config,
)
from memory_benchmark.reporting.native import _aggregate_answer_usage
from memory_benchmark.runners.evaluation import calculate_score_statistics
from memory_benchmark.storage import ExperimentPaths, atomic_write_json, read_jsonl

_VALID_CAPABILITIES = tuple(UnifiedCapability)
_VALID_CAPABILITY_VALUES = frozenset(cap.value for cap in _VALID_CAPABILITIES)


def aggregate_suite_runs(
    run_dirs: Sequence[str | Path],
    *,
    project_root: str | Path = ".",
    allow_diagnostic: bool = False,
    output_path: str | Path | None = None,
) -> dict[str, Any]:
    """验证并聚合适配 `configs/suite.yaml` 的五基准逐题分数，生成 6 类融合报告。"""
    if not run_dirs:
        raise ConfigurationError("aggregate requires at least one explicit --runs directory")

    app_cfg = load_app_config(project_root)
    suite_cfg = load_suite_config(project_root)

    loaded_runs: list[dict[str, Any]] = []
    seen_benchmarks: set[str] = set()
    compatibility_issues: list[str] = []

    for raw_dir in run_dirs:
        run_info = _load_and_validate_single_run(
            run_dir=Path(raw_dir),
            suite_cfg=suite_cfg,
            app_cfg=app_cfg,
            seen_benchmarks=seen_benchmarks,
        )
        seen_benchmarks.add(run_info["benchmark_name"])
        compatibility_issues.extend(run_info["issues"])
        loaded_runs.append(run_info)

    missing_benchmarks = [
        name for name in suite_cfg.benchmarks if name not in seen_benchmarks
    ]
    if missing_benchmarks:
        compatibility_issues.append(
            f"missing required suite benchmarks: {', '.join(missing_benchmarks)}"
        )

    compatibility_issues.extend(_check_cross_run_compatibility(loaded_runs))

    if compatibility_issues and not allow_diagnostic:
        joined = "\n- ".join(compatibility_issues)
        raise ConfigurationError(
            "Formal fusion report rejected incompatible or incomplete runs "
            f"(pass --diagnostic only for non-formal inspection):\n- {joined}"
        )

    # 校验复合键唯一性并按能力标签过滤进入 6 类池
    seen_composite_keys: set[tuple[str, str, str]] = set()
    pooled_mapped_records: list[dict[str, Any]] = []
    per_benchmark_summary: dict[str, dict[str, Any]] = {}
    total_raw_questions = 0
    total_excluded_unmapped = 0

    for run_info in loaded_runs:
        bench = run_info["benchmark_name"]
        variant = run_info["benchmark_variant"]
        bench_mapped: list[dict[str, Any]] = []
        bench_unmapped = 0

        for rec in run_info["score_records"]:
            qid = str(rec.get("question_id") or "").strip()
            if not qid:
                raise ConfigurationError(f"{bench}: score record missing question_id")
            comp_key = (bench, variant, qid)
            if comp_key in seen_composite_keys:
                raise ConfigurationError(
                    f"Duplicate question across suite inputs for composite key {comp_key}"
                )
            seen_composite_keys.add(comp_key)

            raw_score = rec.get("score")
            if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                raise ConfigurationError(f"{bench}/{qid}: invalid non-numeric score {raw_score!r}")
            score_val = float(raw_score)
            if score_val < 0.0 or score_val > 1.0:
                raise ConfigurationError(
                    f"{bench}/{qid}: score {score_val} is outside normalized [0.0, 1.0] scale"
                )

            cap_val = rec.get("capability")
            if cap_val is None or str(cap_val).strip() == "":
                bench_unmapped += 1
                continue
            cap_str = str(cap_val).strip()
            if cap_str not in _VALID_CAPABILITY_VALUES:
                raise ConfigurationError(
                    f"{bench}/{qid}: invalid capability '{cap_str}' outside unified 6 capabilities"
                )

            enriched = dict(rec)
            enriched["_benchmark_name"] = bench
            enriched["_capability"] = cap_str
            bench_mapped.append(enriched)
            pooled_mapped_records.append(enriched)

        total_raw_questions += len(run_info["score_records"])
        total_excluded_unmapped += bench_unmapped
        bench_stats = calculate_score_statistics(bench_mapped)
        per_benchmark_summary[bench] = {
            "run_id": run_info["run_id"],
            "run_dir": str(run_info["run_dir"]),
            "benchmark_variant": variant,
            "primary_metric": run_info["primary_metric"],
            "raw_question_count": len(run_info["score_records"]),
            "mapped_question_count": len(bench_mapped),
            "excluded_unmapped_count": bench_unmapped,
            "scored_questions": bench_stats["scored_questions"],
            "missing_prediction_count": bench_stats["missing_prediction_count"],
            "undecidable_count": bench_stats["undecidable_count"],
            "judge_error_count": bench_stats["judge_error_count"],
            "scoring_coverage": bench_stats["scoring_coverage"],
            "mapped_micro_score": bench_stats["overall_score"],
            "conditional_score": bench_stats["conditional_score"],
            "efficiency_metrics": run_info["efficiency_metrics"],
        }

    overall_stats = calculate_score_statistics(pooled_mapped_records)
    six_capabilities: list[dict[str, Any]] = []
    for cap in _VALID_CAPABILITIES:
        cap_records = [r for r in pooled_mapped_records if r["_capability"] == cap.value]
        st = calculate_score_statistics(cap_records)
        six_capabilities.append(
            {
                "capability": cap.value,
                "label_zh": cap.label_zh,
                "layer": cap.layer,
                "expected_questions": st["total_questions"],
                "scored_questions": st["scored_questions"],
                "missing_prediction_count": st["missing_prediction_count"],
                "undecidable_count": st["undecidable_count"],
                "judge_error_count": st["judge_error_count"],
                "scoring_coverage": st["scoring_coverage"],
                "micro_score": st["overall_score"],
                "conditional_score": st["conditional_score"],
                "provisional": st["provisional"],
            }
        )

    provisional = bool(compatibility_issues or overall_stats["provisional"])
    formal_eligible = not compatibility_issues and not overall_stats["provisional"]
    report: dict[str, Any] = {
        "report_type": "fusion_six_capability",
        "suite_name": suite_cfg.suite_name,
        "protocol_version": suite_cfg.protocol_version,
        "aggregation": suite_cfg.aggregation,
        "score_scale": suite_cfg.score_scale,
        "formal_eligible": formal_eligible,
        "provisional": provisional,
        "diagnostic_reasons": compatibility_issues,
        "benchmarks_present": sorted(seen_benchmarks),
        "benchmarks_missing": missing_benchmarks,
        "overall_micro_score": overall_stats["overall_score"],
        "conditional_micro_score": overall_stats["conditional_score"],
        "question_counts": {
            "total_native_questions": total_raw_questions,
            "excluded_unmapped_questions": total_excluded_unmapped,
            "expected_mapped_questions": overall_stats["total_questions"],
            "completed_mapped_questions": (
                overall_stats["total_questions"] - overall_stats["missing_prediction_count"]
            ),
            "scored_mapped_questions": overall_stats["scored_questions"],
            "missing_prediction_count": overall_stats["missing_prediction_count"],
            "undecidable_count": overall_stats["undecidable_count"],
            "judge_error_count": overall_stats["judge_error_count"],
            "scoring_coverage": overall_stats["scoring_coverage"],
        },
        "six_capabilities": six_capabilities,
        "per_benchmark_contributions": per_benchmark_summary,
        "efficiency_summary": {
            bench: info["efficiency_metrics"]
            for bench, info in per_benchmark_summary.items()
        },
        "memory_server": loaded_runs[0]["memory_server"] if loaded_runs else {},
    }

    if output_path is not None:
        atomic_write_json(output_path, report)
    return report


def _load_and_validate_single_run(
    *,
    run_dir: Path,
    suite_cfg: SuiteConfig,
    app_cfg: AppConfig,
    seen_benchmarks: set[str],
) -> dict[str, Any]:
    resolved_dir = run_dir.expanduser().resolve()
    if not resolved_dir.is_dir():
        raise ConfigurationError(f"Run directory not found: {run_dir}")

    paths = ExperimentPaths(run_dir=resolved_dir)
    if not paths.manifest_path.is_file():
        raise ConfigurationError(
            f"Run '{resolved_dir}' missing manifest.json; unverifiable legacy runs cannot be aggregated"
        )
    manifest = json.loads(paths.manifest_path.read_text(encoding="utf-8"))
    bench_name = str(manifest.get("benchmark_name") or "").strip().lower()
    if not bench_name:
        raise ConfigurationError(f"Run '{resolved_dir}' manifest missing benchmark_name")
    if bench_name in seen_benchmarks:
        raise ConfigurationError(f"Duplicate benchmark '{bench_name}' among --runs")
    if bench_name not in suite_cfg.benchmarks:
        raise ConfigurationError(
            f"Benchmark '{bench_name}' is not part of fusion suite '{suite_cfg.suite_name}'"
        )

    spec = suite_cfg.benchmarks[bench_name]
    primary_metric = spec.primary_metric
    eval_summary_path = paths.metric_summary_path(primary_metric)
    eval_scores_path = paths.metric_scores_path(primary_metric)
    if not eval_summary_path.is_file() or not eval_scores_path.is_file():
        raise ConfigurationError(
            f"{bench_name}: required primary metric '{primary_metric}' artifacts missing in {resolved_dir}"
        )

    eval_summary = json.loads(eval_summary_path.read_text(encoding="utf-8"))
    score_records = read_jsonl(eval_scores_path)
    if not score_records:
        raise ConfigurationError(f"{bench_name}: primary score file is empty: {eval_scores_path}")

    issues: list[str] = []
    variant = str(manifest.get("benchmark_variant") or "default").strip()
    if variant != spec.variant:
        issues.append(f"{bench_name}: variant '{variant}' != suite expected '{spec.variant}'")
    if bool(manifest.get("is_smoke")):
        issues.append(f"{bench_name}: smoke run (is_smoke=True) cannot enter formal aggregation")
    memory_server = manifest.get("memory_server")
    if not isinstance(memory_server, dict):
        issues.append(f"{bench_name}: manifest missing declared memory_server metadata")
        memory_server = {}

    eval_proto = eval_summary.get("evaluation_protocol")
    if not isinstance(eval_proto, dict):
        issues.append(f"{bench_name}: evaluation summary missing evaluation_protocol snapshot")
        eval_proto = {}

    if (
        bool(manifest.get("is_mock"))
        or manifest.get("method_name") == "mock"
        or memory_server.get("provider_method") == "mock"
        or bool(eval_proto.get("is_mock_judge"))
    ):
        issues.append(f"{bench_name}: mock provider/LLM run cannot enter formal aggregation")

    if bool(manifest.get("dataset_was_truncated")):
        issues.append(f"{bench_name}: truncated subset cannot impersonate full suite run")

    if not manifest.get("question_set_sha256"):
        issues.append(f"{bench_name}: manifest missing question_set_sha256 data identity")

    shared_proto = manifest.get("shared_protocol")
    if not isinstance(shared_proto, dict) or not shared_proto.get("benchmark_profile"):
        issues.append(f"{bench_name}: manifest missing shared_protocol.benchmark_profile snapshot")
        shared_proto = {}

    if manifest.get("status") != "completed" or int(manifest.get("failed_conversations") or 0) > 0:
        issues.append(
            f"{bench_name}: incomplete run status='{manifest.get('status')}' "
            f"failed_conversations={manifest.get('failed_conversations')}"
        )

    if int(eval_summary.get("missing_questions") or 0) > 0:
        issues.append(
            f"{bench_name}: missing_questions={eval_summary.get('missing_questions')}"
        )

    if (
        bool(eval_summary.get("provisional"))
        or int(eval_summary.get("undecidable_count") or 0) > 0
        or int(eval_summary.get("judge_error_count") or 0) > 0
    ):
        issues.append(
            f"{bench_name}: contains provisional UNDECIDABLE ({eval_summary.get('undecidable_count', 0)}) "
            f"or JUDGE_ERROR ({eval_summary.get('judge_error_count', 0)}) verdicts"
        )

    manifest_pred_sha = manifest.get("prediction_file_sha256")
    eval_pred_sha = eval_summary.get("prediction_file_sha256")
    if manifest_pred_sha and eval_pred_sha and manifest_pred_sha != eval_pred_sha:
        issues.append(
            f"{bench_name}: evaluation scores are stale relative to updated predictions (re-run eval)"
        )

    # 检查单 Benchmark 的有效语义配置是否遵循当前 suite/profile 协议（允许全体切换同一 model，但 Prompt 与预算不得单独漂移）
    bench_prof_snapshot = shared_proto.get("benchmark_profile") or {}
    expected_prof = app_cfg.profile(bench_name)
    if bench_prof_snapshot:
        if (
            bench_prof_snapshot.get("answer_prompt_sha256")
            and bench_prof_snapshot.get("answer_prompt_sha256") != expected_prof.prompts.answer_prompt_sha256()
        ):
            issues.append(f"{bench_name}: answer_prompt_sha256 differs from agreed benchmark profile")
        ans_snap = bench_prof_snapshot.get("answer_llm") or {}
        if ans_snap:
            for field_name in ("temperature", "max_tokens", "max_context_tokens"):
                if ans_snap.get(field_name) != getattr(expected_prof.answer_llm, field_name):
                    issues.append(
                        f"{bench_name}: answer_llm.{field_name}={ans_snap.get(field_name)!r} "
                        f"differs from suite profile {getattr(expected_prof.answer_llm, field_name)!r}"
                    )
        recorded_judge_sha = (
            eval_proto.get("judge_prompt_sha256")
            or bench_prof_snapshot.get("judge_prompt_sha256")
        )
        if primary_metric == "llm_judge" and recorded_judge_sha != expected_prof.prompts.judge_prompt_sha256():
            issues.append(f"{bench_name}: judge_prompt_sha256 differs from agreed benchmark profile")
        judge_snap = eval_proto.get("judge_llm") or bench_prof_snapshot.get("judge_llm") or {}
        if primary_metric == "llm_judge" and judge_snap:
            for field_name in ("temperature", "max_tokens", "max_context_tokens"):
                if judge_snap.get(field_name) != getattr(expected_prof.judge_llm, field_name):
                    issues.append(
                        f"{bench_name}: judge_llm.{field_name}={judge_snap.get(field_name)!r} "
                        f"differs from suite profile {getattr(expected_prof.judge_llm, field_name)!r}"
                    )

    pred_summary = (
        json.loads(paths.summary_path.read_text(encoding="utf-8"))
        if paths.summary_path.is_file()
        else {}
    )
    eff = dict(pred_summary.get("efficiency_metrics") or {})
    if paths.method_predictions_path.is_file():
        usage = _aggregate_answer_usage(read_jsonl(paths.method_predictions_path))
        if usage:
            eff["answer_llm_usage"] = usage

    return {
        "run_dir": resolved_dir,
        "run_id": manifest.get("run_id") or resolved_dir.name,
        "benchmark_name": bench_name,
        "benchmark_variant": variant,
        "primary_metric": primary_metric,
        "manifest": manifest,
        "memory_server": memory_server,
        "shared_protocol": shared_proto,
        "eval_protocol": eval_proto,
        "eval_summary": eval_summary,
        "score_records": score_records,
        "efficiency_metrics": eff,
        "issues": issues,
    }


def _check_cross_run_compatibility(loaded_runs: list[dict[str, Any]]) -> list[str]:
    if len(loaded_runs) <= 1:
        return []
    issues: list[str] = []
    ref = loaded_runs[0]
    ref_server = ref["memory_server"]
    ref_shared = ref["shared_protocol"].get("shared_global") or {}
    ref_proto_ver = ref["shared_protocol"].get("protocol_version")
    ref_answer_llm = (ref["shared_protocol"].get("benchmark_profile") or {}).get("answer_llm") or {}
    ref_judge_models = [
        (r["eval_protocol"].get("judge_llm") or (r["shared_protocol"].get("benchmark_profile") or {}).get("judge_llm") or {})
        for r in loaded_runs
        if r["primary_metric"] == "llm_judge"
    ]
    ref_judge = ref_judge_models[0] if ref_judge_models else {}

    for run_info in loaded_runs[1:]:
        bench = run_info["benchmark_name"]
        srv = run_info["memory_server"]
        for key in ("provider_method", "declared_method", "declared_version"):
            if srv.get(key) != ref_server.get(key):
                issues.append(
                    f"{bench}: memory_server.{key}='{srv.get(key)}' conflicts with "
                    f"{ref['benchmark_name']} '{ref_server.get(key)}'"
                )
        if run_info["shared_protocol"].get("protocol_version") != ref_proto_ver:
            issues.append(f"{bench}: shared_protocol.protocol_version mismatch")
        if (run_info["shared_protocol"].get("shared_global") or {}) != ref_shared:
            issues.append(f"{bench}: shared_global baseline differs from {ref['benchmark_name']}")

        ans_llm = (run_info["shared_protocol"].get("benchmark_profile") or {}).get("answer_llm") or {}
        if ans_llm.get("model") != ref_answer_llm.get("model") or ans_llm.get("base_url") != ref_answer_llm.get("base_url"):
            issues.append(
                f"{bench}: answer_llm model/base_url ({ans_llm.get('model')}) differs from "
                f"{ref['benchmark_name']} ({ref_answer_llm.get('model')})"
            )

        if run_info["primary_metric"] == "llm_judge" and ref_judge:
            j_llm = (
                run_info["eval_protocol"].get("judge_llm")
                or (run_info["shared_protocol"].get("benchmark_profile") or {}).get("judge_llm")
                or {}
            )
            if j_llm.get("model") != ref_judge.get("model") or j_llm.get("temperature") != ref_judge.get("temperature"):
                issues.append(
                    f"{bench}: actual judge_llm ({j_llm.get('model')}, temp={j_llm.get('temperature')}) "
                    f"conflicts with suite judge_llm ({ref_judge.get('model')}, temp={ref_judge.get('temperature')})"
                )

    return issues


__all__ = ["aggregate_suite_runs"]
