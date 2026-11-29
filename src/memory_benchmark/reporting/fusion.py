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
from memory_benchmark.runners.prediction import compute_question_set_sha256_from_public_records
from memory_benchmark.storage import (
    ExperimentPaths,
    atomic_write_json,
    file_sha256,
    read_jsonl,
)

_VALID_CAPABILITIES = tuple(UnifiedCapability)
_VALID_CAPABILITY_VALUES = frozenset(cap.value for cap in _VALID_CAPABILITIES)


def aggregate_suite_runs(
    run_dirs: Sequence[str | Path],
    *,
    project_root: str | Path = ".",
    allow_diagnostic: bool = False,
    output_path: str | Path | None = None,
    suite_path: str | Path | None = None,
) -> dict[str, Any]:
    """验证并聚合适配 `configs/suite.yaml` 的五基准逐题分数，生成 6 类融合报告。"""
    if not run_dirs:
        raise ConfigurationError("aggregate requires at least one explicit --runs directory")

    app_cfg = load_app_config(project_root)
    suite_cfg = load_suite_config(project_root, suite_path=suite_path)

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


def _index_unique_jsonl(
    path: Path,
    *,
    bench_name: str,
    artifact_name: str,
    allow_empty: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    if not path.is_file():
        raise ConfigurationError(f"{bench_name}: required artifact '{artifact_name}' missing: {path}")
    records = read_jsonl(path)
    if not records and not allow_empty:
        raise ConfigurationError(f"{bench_name}: required artifact '{artifact_name}' is empty: {path}")
    indexed: dict[str, dict[str, Any]] = {}
    for rec in records:
        raw_qid = rec.get("question_id")
        if not isinstance(raw_qid, str) or not raw_qid.strip():
            raise ConfigurationError(f"{bench_name}: record in {artifact_name} missing question_id")
        qid = raw_qid.strip()
        if qid in indexed:
            raise ConfigurationError(
                f"{bench_name}: Duplicate question '{qid}' in {artifact_name} ({path})"
            )
        indexed[qid] = rec
    return records, indexed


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
    public_rows, public_by_id = _index_unique_jsonl(
        paths.public_questions_path,
        bench_name=bench_name,
        artifact_name="public_questions",
    )
    _, private_by_id = _index_unique_jsonl(
        paths.evaluator_private_labels_path,
        bench_name=bench_name,
        artifact_name="evaluator_private_labels",
    )
    score_records, score_by_id = _index_unique_jsonl(
        eval_scores_path,
        bench_name=bench_name,
        artifact_name=f"answer_scores.{primary_metric}",
    )

    public_ids = set(public_by_id)
    private_ids = set(private_by_id)
    score_ids = set(score_by_id)
    if public_ids != private_ids:
        raise ConfigurationError(
            f"{bench_name}: public_questions and evaluator_private_labels question_id sets do not match"
        )
    if not score_ids.issubset(public_ids):
        extra = sorted(score_ids - public_ids)[:5]
        raise ConfigurationError(
            f"{bench_name}: score file contains unknown question_ids not in public_questions: {extra}"
        )

    issues: list[str] = []
    if score_ids != public_ids:
        issues.append(
            f"{bench_name}: answer_scores.{primary_metric}.jsonl covers {len(score_ids)}/{len(public_ids)} public_questions"
        )

    pred_rows: list[dict[str, Any]] = []
    if paths.method_predictions_path.is_file():
        pred_rows, pred_by_id = _index_unique_jsonl(
            paths.method_predictions_path,
            bench_name=bench_name,
            artifact_name="method_predictions",
            allow_empty=True,
        )
        pred_ids = set(pred_by_id)
        if not pred_ids.issubset(public_ids):
            extra = sorted(pred_ids - public_ids)[:5]
            raise ConfigurationError(
                f"{bench_name}: method_predictions contains unknown question_ids: {extra}"
            )
        if pred_ids != public_ids:
            issues.append(
                f"{bench_name}: method_predictions covers {len(pred_ids)}/{len(public_ids)} public_questions"
            )
    else:
        issues.append(
            f"{bench_name}: missing method_predictions.jsonl artifact: {paths.method_predictions_path}"
        )

    if paths.answer_prompts_path.is_file():
        _, prompt_by_id = _index_unique_jsonl(
            paths.answer_prompts_path,
            bench_name=bench_name,
            artifact_name="answer_prompts",
            allow_empty=True,
        )
        prompt_ids = set(prompt_by_id)
        if not prompt_ids.issubset(public_ids):
            extra = sorted(prompt_ids - public_ids)[:5]
            raise ConfigurationError(
                f"{bench_name}: answer_prompts contains unknown question_ids: {extra}"
            )
        if prompt_ids != public_ids:
            issues.append(
                f"{bench_name}: answer_prompts covers {len(prompt_ids)}/{len(public_ids)} public_questions"
            )
    else:
        issues.append(
            f"{bench_name}: missing answer_prompts.prediction.jsonl artifact: {paths.answer_prompts_path}"
        )

    for qid in sorted(public_ids & score_ids):
        if public_by_id[qid].get("capability") != score_by_id[qid].get("capability"):
            raise ConfigurationError(
                f"{bench_name}/{qid}: score capability disagrees with public_questions.jsonl"
            )

    computed_qsha = compute_question_set_sha256_from_public_records(public_rows)
    manifest_qsha = manifest.get("question_set_sha256")
    if not manifest_qsha:
        issues.append(f"{bench_name}: manifest missing question_set_sha256 data identity")
    elif manifest_qsha != computed_qsha:
        issues.append(
            f"{bench_name}: public_questions.jsonl SHA-256 differs from manifest question_set_sha256"
        )
    if spec.expected_question_set_sha256 and computed_qsha != spec.expected_question_set_sha256:
        issues.append(
            f"{bench_name}: question_set_sha256 differs from suite contract (subset or altered dataset)"
        )

    native_count = len(public_rows)
    if manifest.get("expected_questions") is not None and int(manifest.get("expected_questions")) != native_count:
        issues.append(
            f"{bench_name}: manifest expected_questions={manifest.get('expected_questions')} "
            f"!= public_questions count {native_count}"
        )
    if spec.expected_native_questions is not None and native_count != spec.expected_native_questions:
        issues.append(
            f"{bench_name}: native question count {native_count} != suite expected {spec.expected_native_questions}"
        )
    mapped_from_public = sum(
        1
        for row in public_rows
        if row.get("capability") is not None
        and str(row.get("capability")).strip() in _VALID_CAPABILITY_VALUES
    )
    if spec.expected_mapped_questions is not None and mapped_from_public != spec.expected_mapped_questions:
        issues.append(
            f"{bench_name}: mapped six-capability count {mapped_from_public} != suite expected {spec.expected_mapped_questions}"
        )

    variant = str(manifest.get("benchmark_variant") or "default").strip()
    if variant != spec.variant:
        issues.append(f"{bench_name}: variant '{variant}' != suite expected '{spec.variant}'")
    if bool(manifest.get("streaming", False)) != bool(spec.streaming):
        issues.append(
            f"{bench_name}: streaming={bool(manifest.get('streaming', False))} != suite expected {bool(spec.streaming)}"
        )
    if bool(manifest.get("is_smoke")):
        issues.append(f"{bench_name}: smoke run (is_smoke=True) cannot enter formal aggregation")

    memory_server = manifest.get("memory_server")
    if not isinstance(memory_server, dict):
        issues.append(f"{bench_name}: manifest missing declared memory_server metadata")
        memory_server = {}
    else:
        declared_method = str(memory_server.get("declared_method") or "").strip()
        declared_version = str(memory_server.get("declared_version") or "").strip()
        if not declared_method or declared_method.lower() == "undeclared":
            issues.append(
                f"{bench_name}: memory_server.declared_method is '{declared_method or 'missing'}' "
                "(formal report requires explicit --server-method)"
            )
        if not declared_version or declared_version.lower() == "undeclared":
            issues.append(
                f"{bench_name}: memory_server.declared_version is '{declared_version or 'missing'}' "
                "(formal report requires explicit --server-version)"
            )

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

    shared_proto = manifest.get("shared_protocol")
    if not isinstance(shared_proto, dict) or not shared_proto.get("benchmark_profile"):
        issues.append(f"{bench_name}: manifest missing shared_protocol.benchmark_profile snapshot")
        shared_proto = {}

    if manifest.get("status") != "completed" or int(manifest.get("failed_conversations") or 0) > 0:
        issues.append(
            f"{bench_name}: incomplete run status='{manifest.get('status')}' "
            f"failed_conversations={manifest.get('failed_conversations')}"
        )

    live_stats = calculate_score_statistics(score_records)
    if live_stats["missing_prediction_count"] > 0 or int(eval_summary.get("missing_questions") or 0) > 0:
        issues.append(
            f"{bench_name}: missing_prediction_count={live_stats['missing_prediction_count']} "
            f"(summary missing_questions={eval_summary.get('missing_questions', 0)})"
        )

    if (
        live_stats["provisional"]
        or live_stats["undecidable_count"] > 0
        or live_stats["judge_error_count"] > 0
        or bool(eval_summary.get("provisional"))
        or int(eval_summary.get("undecidable_count") or 0) > 0
        or int(eval_summary.get("judge_error_count") or 0) > 0
    ):
        issues.append(
            f"{bench_name}: contains provisional UNDECIDABLE ({live_stats['undecidable_count']}) "
            f"or JUDGE_ERROR ({live_stats['judge_error_count']}) verdicts"
        )

    live_eo_errors = sum(
        1
        for rec in score_records
        if isinstance(rec.get("details"), dict)
        and isinstance(rec["details"].get("event_ordering_metrics"), dict)
        and rec["details"]["event_ordering_metrics"].get("status") == "error"
    )
    summary_eo_errors = max(
        int(eval_summary.get("event_ordering_error_count") or 0),
        int(((eval_summary.get("event_ordering_metrics") or {}).get("error_count")) or 0),
    )
    if live_eo_errors > 0 or summary_eo_errors > 0:
        issues.append(
            f"{bench_name}: contains event_ordering alignment error(s) "
            f"(error_count={max(live_eo_errors, summary_eo_errors)})"
        )

    if paths.method_predictions_path.is_file():
        actual_pred_sha = file_sha256(paths.method_predictions_path)
        manifest_pred_sha = manifest.get("prediction_file_sha256")
        eval_pred_sha = eval_summary.get("prediction_file_sha256")
        stage_eval_sha = (
            (((manifest.get("stages") or {}).get("eval") or {}).get(primary_metric) or {}).get("prediction_file_sha256")
        )
        if not manifest_pred_sha or manifest_pred_sha != actual_pred_sha:
            issues.append(
                f"{bench_name}: manifest prediction_file_sha256 is missing or stale relative to method_predictions.jsonl"
            )
        if not eval_pred_sha or eval_pred_sha != actual_pred_sha:
            issues.append(
                f"{bench_name}: evaluation scores are stale or mismatched relative to method_predictions.jsonl on disk (re-run eval)"
            )
        if stage_eval_sha and stage_eval_sha != actual_pred_sha:
            issues.append(
                f"{bench_name}: manifest eval stage prediction_file_sha256 is stale relative to method_predictions.jsonl"
            )

    # 检查单 Benchmark 的有效语义配置是否遵循当前 suite/profile 协议（优先取实际 stage 快照）
    bench_prof_snapshot = shared_proto.get("benchmark_profile") or {}
    stages_dict = manifest.get("stages") if isinstance(manifest.get("stages"), dict) else {}
    answer_stage = stages_dict.get("answer") or stages_dict.get("query") or {}
    if not isinstance(answer_stage, dict):
        answer_stage = {}
    stage_eval_proto = ((stages_dict.get("eval") or {}).get(primary_metric) or {}).get("evaluation_protocol")
    if isinstance(stage_eval_proto, dict) and stage_eval_proto and eval_proto and stage_eval_proto != eval_proto:
        issues.append(
            f"{bench_name}: manifest eval stage evaluation_protocol disagrees with summary.{primary_metric}.json"
        )

    expected_prof = app_cfg.profile(bench_name)
    effective_answer_prompt_sha = (
        answer_stage.get("answer_prompt_sha256")
        or bench_prof_snapshot.get("answer_prompt_sha256")
    )
    if (
        answer_stage.get("answer_prompt_sha256")
        and bench_prof_snapshot.get("answer_prompt_sha256")
        and answer_stage.get("answer_prompt_sha256") != bench_prof_snapshot.get("answer_prompt_sha256")
    ):
        issues.append(f"{bench_name}: offline answer_prompt_sha256 drifted from manifest benchmark profile")
    if effective_answer_prompt_sha != expected_prof.prompts.answer_prompt_sha256():
        issues.append(f"{bench_name}: answer_prompt_sha256 differs from agreed benchmark profile")

    effective_answer_llm = dict(answer_stage.get("answer_llm") or bench_prof_snapshot.get("answer_llm") or {})
    if not effective_answer_llm:
        issues.append(f"{bench_name}: missing answer_llm semantic configuration snapshot")
    else:
        for field_name in ("temperature", "max_tokens", "max_context_tokens"):
            if effective_answer_llm.get(field_name) != getattr(expected_prof.answer_llm, field_name):
                issues.append(
                    f"{bench_name}: answer_llm.{field_name}={effective_answer_llm.get(field_name)!r} "
                    f"differs from suite profile {getattr(expected_prof.answer_llm, field_name)!r}"
                )

    effective_judge_llm = dict(eval_proto.get("judge_llm") or bench_prof_snapshot.get("judge_llm") or {})
    if primary_metric == "llm_judge":
        if eval_proto.get("evaluator_class") != "LLMJudgeEvaluator" or bool(eval_proto.get("deterministic")):
            issues.append(f"{bench_name}: primary metric 'llm_judge' must use non-deterministic LLMJudgeEvaluator")
        expected_mode = "rubric" if bench_name == "beam" else "binary"
        if eval_proto.get("evaluator_mode") != expected_mode:
            issues.append(
                f"{bench_name}: evaluator_mode={eval_proto.get('evaluator_mode')!r} != expected {expected_mode!r}"
            )
        expected_per_rubric = bench_name == "beam"
        if eval_proto.get("per_rubric") is not expected_per_rubric:
            issues.append(
                f"{bench_name}: per_rubric={eval_proto.get('per_rubric')!r} != expected {expected_per_rubric!r}"
            )
        expected_event_ordering = bench_name == "beam"
        if eval_proto.get("compute_event_ordering") is not expected_event_ordering:
            issues.append(
                f"{bench_name}: compute_event_ordering={eval_proto.get('compute_event_ordering')!r} "
                f"!= expected {expected_event_ordering!r}"
            )
        recorded_judge_sha = (
            eval_proto.get("judge_prompt_sha256")
            or bench_prof_snapshot.get("judge_prompt_sha256")
        )
        if recorded_judge_sha != expected_prof.prompts.judge_prompt_sha256():
            issues.append(f"{bench_name}: judge_prompt_sha256 differs from agreed benchmark profile")
        if not effective_judge_llm:
            issues.append(f"{bench_name}: missing judge_llm semantic configuration snapshot")
        else:
            for field_name in ("temperature", "max_tokens", "max_context_tokens"):
                if effective_judge_llm.get(field_name) != getattr(expected_prof.judge_llm, field_name):
                    issues.append(
                        f"{bench_name}: judge_llm.{field_name}={effective_judge_llm.get(field_name)!r} "
                        f"differs from suite profile {getattr(expected_prof.judge_llm, field_name)!r}"
                    )
    else:
        if eval_proto.get("metric_name") != primary_metric or not bool(eval_proto.get("deterministic", True)):
            issues.append(
                f"{bench_name}: deterministic primary metric '{primary_metric}' evaluation_protocol mismatch"
            )

    pred_summary = (
        json.loads(paths.summary_path.read_text(encoding="utf-8"))
        if paths.summary_path.is_file()
        else {}
    )
    eff = dict(pred_summary.get("efficiency_metrics") or {})
    if pred_rows:
        usage = _aggregate_answer_usage(pred_rows)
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
        "effective_answer_llm": effective_answer_llm,
        "effective_judge_llm": effective_judge_llm,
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
    ref_answer_llm = ref["effective_answer_llm"] or {}
    judge_runs = [r for r in loaded_runs if r["primary_metric"] == "llm_judge"]
    ref_judge_run = judge_runs[0] if judge_runs else None
    ref_judge = ref_judge_run["effective_judge_llm"] if ref_judge_run else {}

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

        ans_llm = run_info["effective_answer_llm"] or {}
        for field_name in ("base_url", "model", "temperature", "max_context_tokens"):
            if ans_llm.get(field_name) != ref_answer_llm.get(field_name):
                issues.append(
                    f"{bench}: answer_llm.{field_name} ({ans_llm.get(field_name)!r}) differs from "
                    f"{ref['benchmark_name']} ({ref_answer_llm.get(field_name)!r})"
                )

    if ref_judge_run is not None:
        for run_info in judge_runs[1:]:
            bench = run_info["benchmark_name"]
            j_llm = run_info["effective_judge_llm"] or {}
            for field_name in ("base_url", "model", "temperature", "max_tokens", "max_context_tokens"):
                if j_llm.get(field_name) != ref_judge.get(field_name):
                    issues.append(
                        f"{bench}: judge_llm.{field_name} ({j_llm.get(field_name)!r}) conflicts with "
                        f"{ref_judge_run['benchmark_name']} ({ref_judge.get(field_name)!r})"
                    )

    return issues


__all__ = ["aggregate_suite_runs"]
