"""统一 Answer-Level 评测运行器 (Evaluation Runner)。

读取预测阶段产出的标准 Artifacts (`public_questions.jsonl`、`method_predictions.jsonl`、
`evaluator_private_labels.jsonl`)，重建强类型领域实体 `(Question, AnswerResult, GoldAnswerInfo)`，
并调用任意实现了 `AnswerEvaluator` 协议的评估器计算单题得分与分类汇总。
"""

from __future__ import annotations

import json
import math
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from memory_benchmark.core import (
    AnswerResult,
    ConfigurationError,
    GoldAnswerInfo,
    Question,
)
from memory_benchmark.evaluators import AnswerEvaluator
from memory_benchmark.storage import (
    ExperimentPaths,
    atomic_write_json,
    atomic_write_jsonl,
    file_sha256,
    read_jsonl,
)
from memory_benchmark.utils.run_logger import (
    ExperimentProgress,
    RunLogger,
    sanitize_log_text,
)


@dataclass(frozen=True)
class EvaluationRunSummary:
    """一次 Answer-Level 离线评测的机器可读摘要。"""

    run_id: str
    benchmark_name: str
    metric_name: str
    total_questions: int
    mean_score: float | None
    correct_count: int | None
    score_path: str
    summary_path: str
    missing_questions: int = 0
    completion_rate: float | None = None
    conditional_mean_score: float | None = None
    scorable_mean_score: float | None = None
    human_review_count: int = 0
    judge_error_count: int = 0
    event_ordering_error_count: int = 0
    undecidable_count: int = 0
    scored_questions: int = 0
    scoring_coverage: float | None = None
    provisional: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_artifact_evaluation(
    run_dir: str | Path,
    evaluator: AnswerEvaluator,
    expected_benchmark: str | None = None,
    max_workers: int = 1,
    *,
    protocol_snapshot: dict[str, Any] | None = None,
    progress: ExperimentProgress | None = None,
    remove_progress_on_finish: bool = False,
) -> EvaluationRunSummary:
    """基于标准 Artifacts 运行单个 AnswerEvaluator，计算得分并更新评估 Stage 配置快照。"""

    paths = ExperimentPaths.create(run_dir)
    manifest = _read_json_object(paths.manifest_path, payload_name="manifest")
    benchmark_name = _require_non_empty_string(
        manifest.get("benchmark_name"),
        "manifest benchmark_name",
    )
    if expected_benchmark is not None and benchmark_name != expected_benchmark:
        raise ConfigurationError(
            f"artifact benchmark mismatch: expected {expected_benchmark}, got {benchmark_name}"
        )
    run_id = _require_non_empty_string(manifest.get("run_id"), "manifest run_id")

    public_records = _read_required_jsonl(
        paths.public_questions_path, artifact_name="public_questions"
    )
    prediction_records = _read_required_jsonl(
        paths.method_predictions_path, artifact_name="method_predictions"
    )
    private_records = _read_required_jsonl(
        paths.evaluator_private_labels_path, artifact_name="evaluator_private_labels"
    )

    public_by_id, ordered_question_ids = _index_records(
        public_records,
        source_path=paths.public_questions_path,
        artifact_name="public_questions",
    )
    prediction_by_id, _ = _index_records(
        prediction_records,
        source_path=paths.method_predictions_path,
        artifact_name="method_predictions",
    )
    private_by_id, _ = _index_records(
        private_records,
        source_path=paths.evaluator_private_labels_path,
        artifact_name="evaluator_private_labels",
    )
    _validate_matching_question_ids(
        public_by_id=public_by_id,
        prediction_by_id=prediction_by_id,
        private_by_id=private_by_id,
    )

    should_skip_category = getattr(evaluator, "should_skip_category", None)

    def _category_skipped(question_id: str) -> bool:
        if not callable(should_skip_category):
            return False
        return bool(should_skip_category(public_by_id[question_id].get("category")))

    completed_question_ids = [
        qid
        for qid in ordered_question_ids
        if qid in prediction_by_id and not _category_skipped(qid)
    ]
    missing_question_ids = [
        qid
        for qid in ordered_question_ids
        if qid not in prediction_by_id and not _category_skipped(qid)
    ]
    eligible_question_ids = completed_question_ids

    logger = RunLogger(paths.logs_dir)
    metric_label = str(getattr(evaluator, "metric_name", None) or "evaluator")
    logger.log_event(
        "eval_started",
        {
            "run_id": run_id,
            "benchmark_name": benchmark_name,
            "metric_name": metric_label,
            "eligible_questions": len(eligible_question_ids),
            "missing_questions": len(missing_question_ids),
            "max_workers": max(1, max_workers),
        },
    )
    logger.info(
        f"Evaluation started: run_id={run_id} benchmark={benchmark_name} metric={metric_label} "
        f"questions={len(eligible_question_ids)} missing={len(missing_question_ids)} workers={max(1, max_workers)}",
        to_console=False,
    )

    eval_results = _evaluate_questions(
        evaluator=evaluator,
        public_by_id=public_by_id,
        prediction_by_id=prediction_by_id,
        private_by_id=private_by_id,
        ordered_question_ids=eligible_question_ids,
        max_workers=max_workers,
        benchmark_name=benchmark_name,
        logger=logger,
        progress=progress,
        remove_progress_on_finish=remove_progress_on_finish,
        missing_count=len(missing_question_ids),
    )

    score_records: list[dict[str, Any]] = []
    categories: dict[str, str] = {}
    capabilities: dict[str, str] = {}
    metric_name: str | None = None
    correct_values: list[bool] = []
    eval_by_id = {item["question_id"]: item for item in eval_results}
    fallback_metric_name = getattr(evaluator, "metric_name", None)

    ordered_score_ids = [
        qid
        for qid in ordered_question_ids
        if qid in eval_by_id or qid in missing_question_ids
    ]
    for qid in ordered_score_ids:
        if qid in missing_question_ids:
            public_record = public_by_id[qid]
            result_metric_name = (
                fallback_metric_name
                if isinstance(fallback_metric_name, str) and fallback_metric_name.strip()
                else "unknown"
            )
            if metric_name is None:
                metric_name = result_metric_name
            elif result_metric_name != metric_name:
                raise ConfigurationError(
                    "evaluator returned inconsistent metric_name across questions"
                )
            raw_category = public_record.get("category")
            raw_capability = public_record.get("capability")
            score_records.append(
                {
                    "question_id": qid,
                    "conversation_id": public_record.get("conversation_id"),
                    "metric_name": result_metric_name,
                    "score": 0.0,
                    "is_correct": False,
                    "category": raw_category,
                    "capability": raw_capability,
                    "details": {"status": "missing_prediction"},
                }
            )
            if raw_category is not None:
                categories[qid] = str(raw_category)
            if raw_capability is not None:
                capabilities[qid] = str(raw_capability)
            correct_values.append(False)
            continue
        result_item = eval_by_id[qid]
        qid = result_item["question_id"]
        result_metric_name = result_item["metric_name"]
        if metric_name is None:
            metric_name = result_metric_name
        elif result_metric_name != metric_name:
            raise ConfigurationError(
                "evaluator returned inconsistent metric_name across questions"
            )
        score_records.append(
            {
                "question_id": qid,
                "conversation_id": result_item["conversation_id"],
                "metric_name": result_metric_name,
                "score": result_item["score"],
                "is_correct": result_item["is_correct"],
                "category": result_item.get("category"),
                "capability": result_item.get("capability"),
                "details": result_item["details"],
            }
        )
        if result_item["category"] is not None:
            categories[qid] = str(result_item["category"])
        if result_item.get("capability") is not None:
            capabilities[qid] = str(result_item["capability"])
        if result_item["is_correct"] is not None:
            correct_values.append(bool(result_item["is_correct"]))

    resolved_metric_name = metric_name or getattr(evaluator, "metric_name", None)
    if not isinstance(resolved_metric_name, str) or not resolved_metric_name.strip():
        raise ConfigurationError("evaluator metric_name is required")

    score_path = paths.metric_scores_path(resolved_metric_name)
    summary_path = paths.metric_summary_path(resolved_metric_name)
    stats = calculate_score_statistics(score_records)
    correct_count = stats["correct_count"]
    eo_summary = _build_event_ordering_summary(score_records)
    eo_error_count = int((eo_summary or {}).get("error_count") or 0)
    is_provisional = bool(stats["provisional"] or eo_error_count > 0)

    summary = EvaluationRunSummary(
        run_id=run_id,
        benchmark_name=benchmark_name,
        metric_name=resolved_metric_name,
        total_questions=int(stats["total_questions"]),
        mean_score=stats["overall_score"],
        correct_count=correct_count,
        score_path=str(score_path.resolve()),
        summary_path=str(summary_path.resolve()),
        missing_questions=int(stats["missing_prediction_count"]),
        completion_rate=(
            (int(stats["total_questions"]) - int(stats["missing_prediction_count"]))
            / int(stats["total_questions"])
            if stats["total_questions"]
            else None
        ),
        conditional_mean_score=stats["conditional_score"],
        scorable_mean_score=stats["conditional_score"],
        human_review_count=int(stats["undecidable_count"]) + int(stats["judge_error_count"]),
        judge_error_count=int(stats["judge_error_count"]),
        event_ordering_error_count=eo_error_count,
        undecidable_count=int(stats["undecidable_count"]),
        scored_questions=int(stats["scored_questions"]),
        scoring_coverage=stats["scoring_coverage"],
        provisional=is_provisional,
    )
    summary_dict = summary.to_dict()
    prediction_sha256 = file_sha256(paths.method_predictions_path)
    eval_protocol = _resolve_evaluation_protocol(
        evaluator=evaluator,
        metric_name=resolved_metric_name,
        protocol_snapshot=protocol_snapshot,
    )
    evaluated_at = datetime.now(timezone.utc).isoformat()
    summary_dict["evaluated_at"] = evaluated_at
    summary_dict["prediction_file_sha256"] = prediction_sha256
    summary_dict["evaluation_protocol"] = eval_protocol

    if categories:
        category_breakdown = _build_category_breakdown(score_records, categories)
        if category_breakdown:
            summary_dict["category_breakdown"] = category_breakdown
    if eo_summary is not None:
        summary_dict["event_ordering_metrics"] = eo_summary

    atomic_write_jsonl(score_path, score_records)
    atomic_write_json(summary_path, summary_dict)

    # 同步回写 manifest.json 评估 Stage 实际 Judge 配置，防止离线重评沿用预测阶段旧声明
    stages = dict(manifest.get("stages") or {})
    eval_stages = dict(stages.get("eval") or {})
    eval_stages[resolved_metric_name] = {
        "evaluated_at": evaluated_at,
        "prediction_file_sha256": prediction_sha256,
        "evaluation_protocol": eval_protocol,
        "summary_path": str(summary_path.resolve()),
        "provisional": bool(summary.provisional),
        "judge_error_count": int(summary.judge_error_count),
        "event_ordering_error_count": int(summary.event_ordering_error_count),
    }
    stages["eval"] = eval_stages
    manifest["stages"] = stages
    atomic_write_json(paths.manifest_path, manifest)

    logger.log_event(
        "eval_completed",
        {
            "run_id": run_id,
            "benchmark_name": benchmark_name,
            "metric_name": resolved_metric_name,
            "total_questions": summary.total_questions,
            "scored_questions": summary.scored_questions,
            "missing_questions": summary.missing_questions,
            "undecidable_count": summary.undecidable_count,
            "judge_error_count": summary.judge_error_count,
            "event_ordering_error_count": summary.event_ordering_error_count,
            "mean_score": summary.mean_score,
            "provisional": summary.provisional,
        },
        level="WARNING" if summary.provisional else "INFO",
    )
    logger.info(
        f"Evaluation finished: metric={resolved_metric_name} mean_score={summary.mean_score} "
        f"scored={summary.scored_questions}/{summary.total_questions} undecidable={summary.undecidable_count} "
        f"judge_errors={summary.judge_error_count} eo_errors={summary.event_ordering_error_count}",
        to_console=False,
    )
    return summary


def _resolve_evaluation_protocol(
    *,
    evaluator: AnswerEvaluator,
    metric_name: str,
    protocol_snapshot: dict[str, Any] | None,
) -> dict[str, Any]:
    """提取实际执行评分阶段的 Evaluator / Judge 配置（脱敏）。"""
    eval_proto: dict[str, Any] = {
        "metric_name": metric_name,
        "evaluator_class": type(evaluator).__name__,
        "deterministic": True,
    }
    llm_props = getattr(evaluator, "llm_props", None)
    prompt_props = getattr(evaluator, "prompt_props", None)
    if llm_props is not None and prompt_props is not None:
        eval_proto["deterministic"] = False
        eval_proto["evaluator_mode"] = getattr(evaluator, "mode", "binary")
        eval_proto["per_rubric"] = bool(getattr(evaluator, "per_rubric", False))
        eval_proto["compute_event_ordering"] = bool(
            getattr(evaluator, "compute_event_ordering", False)
        )
        eval_proto["judge_llm"] = llm_props.semantic_dict()
        eval_proto["judge_prompt_sha256"] = prompt_props.judge_prompt_sha256()
        eval_proto["is_mock_judge"] = callable(getattr(evaluator, "completion_fn", None))
    if protocol_snapshot:
        for key in ("judge_llm", "judge_prompt_sha256", "prompts"):
            if key in protocol_snapshot and key not in eval_proto:
                eval_proto[key] = protocol_snapshot[key]
    return eval_proto


def calculate_score_statistics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """全局、category、capability 共用的计分口径。

    缺失预测记 0 并进入 overall。UNDECIDABLE 与 JUDGE_ERROR 不进入自动均分。
    """
    missing: list[dict[str, Any]] = []
    undecidable: list[dict[str, Any]] = []
    judge_errors: list[dict[str, Any]] = []
    decided: list[dict[str, Any]] = []
    for record in records:
        details = record.get("details") if isinstance(record.get("details"), dict) else {}
        verdict = details.get("verdict")
        if details.get("status") == "missing_prediction":
            missing.append(record)
        elif verdict == "JUDGE_ERROR":
            judge_errors.append(record)
        elif verdict == "UNDECIDABLE":
            undecidable.append(record)
        else:
            decided.append(record)

    overall_pool = decided + missing
    total = len(records)
    scored = len(overall_pool)

    def _mean(pool: list[dict[str, Any]]) -> float | None:
        if not pool:
            return None
        return sum(float(item["score"]) for item in pool) / len(pool)

    return {
        "total_questions": total,
        "correct_count": (
            sum(1 for item in decided if item.get("is_correct") is True) if decided else None
        ),
        "partial_count": sum(
            1
            for item in decided
            if isinstance(item.get("details"), dict) and item["details"].get("verdict") == "PARTIAL"
        ),
        "wrong_count": sum(
            1
            for item in decided
            if item.get("is_correct") is False
            and not (
                isinstance(item.get("details"), dict)
                and item["details"].get("verdict") == "PARTIAL"
            )
        ),
        "missing_prediction_count": len(missing),
        "undecidable_count": len(undecidable),
        "judge_error_count": len(judge_errors),
        "scored_questions": scored,
        "scoring_coverage": (scored / total) if total else None,
        "overall_score": _mean(overall_pool),
        "conditional_score": _mean(decided),
        "provisional": bool(undecidable or judge_errors),
    }


def _evaluate_questions(
    *,
    evaluator: AnswerEvaluator,
    public_by_id: dict[str, dict[str, Any]],
    prediction_by_id: dict[str, dict[str, Any]],
    private_by_id: dict[str, dict[str, Any]],
    ordered_question_ids: list[str],
    max_workers: int,
    benchmark_name: str = "",
    logger: RunLogger | None = None,
    progress: ExperimentProgress | None = None,
    remove_progress_on_finish: bool = False,
    missing_count: int = 0,
) -> list[dict[str, Any]]:
    question_args = [
        (
            evaluator,
            public_by_id[qid],
            prediction_by_id[qid],
            private_by_id[qid],
            idx,
        )
        for idx, qid in enumerate(ordered_question_ids)
    ]
    total = len(question_args)
    metric_name = str(getattr(evaluator, "metric_name", None) or "evaluator")
    effective_workers = max(1, int(max_workers))
    owned_progress = progress is None
    active_progress = ExperimentProgress() if owned_progress else progress
    if logger is not None:
        logger.attach_progress(active_progress)

    state_lock = threading.Lock()
    active_workers = 0
    ok_completed = 0
    processed_count = 0
    eval_error_count = 0
    undecidable_count = 0

    def _eval_meta() -> str:
        with state_lock:
            parts = [f"workers={active_workers}/{effective_workers}"]
            if eval_error_count > 0:
                parts.append(f"err={eval_error_count}")
            if undecidable_count > 0:
                parts.append(f"undec={undecidable_count}")
            if missing_count > 0:
                parts.append(f"missing={missing_count}")
        return " ".join(parts)

    prev_on_retry = getattr(evaluator, "on_retry", None)
    has_on_retry = hasattr(evaluator, "on_retry")

    def _judge_retry_hook(info: dict[str, Any]) -> None:
        if logger is not None:
            reason = sanitize_log_text(info.get("reason") or "")
            logger.log_event(
                "judge_retry",
                {
                    "endpoint": info.get("endpoint") or "judge_llm",
                    "attempt": info.get("attempt"),
                    "next_attempt": info.get("next_attempt"),
                    "max_attempts": info.get("max_attempts"),
                    "wait_seconds": info.get("wait_seconds"),
                    "reason": reason,
                },
                level="WARNING",
            )
            logger.warning(
                f"Judge LLM retry ({info.get('endpoint')}) attempt {info.get('attempt')}/{info.get('max_attempts')} "
                f"in {info.get('wait_seconds')}s: {reason}",
                to_console=True,
            )
        if callable(prev_on_retry):
            prev_on_retry(info)

    desc_prefix = f"{benchmark_name} · " if benchmark_name else ""
    results: list[dict[str, Any]] = []
    eval_task = None
    finished_normally = False
    progress_ctx = active_progress if owned_progress else nullcontext(active_progress)

    if has_on_retry:
        setattr(evaluator, "on_retry", _judge_retry_hook)
    try:
        with progress_ctx:
            eval_task = active_progress.begin_stage(
                f"{desc_prefix}Eval ({metric_name})",
                total=total,
                meta=_eval_meta(),
            )

            def _run_eval_item(args: tuple[AnswerEvaluator, dict[str, Any], dict[str, Any], dict[str, Any], int]) -> dict[str, Any]:
                nonlocal active_workers, ok_completed, processed_count, eval_error_count, undecidable_count
                with state_lock:
                    active_workers += 1
                active_progress.update_stage(eval_task, meta=_eval_meta())
                try:
                    item_res = _evaluate_one_question(*args)
                finally:
                    with state_lock:
                        active_workers = max(0, active_workers - 1)

                details = item_res.get("details") if isinstance(item_res.get("details"), dict) else {}
                verdict = details.get("verdict")
                eo_metrics = details.get("event_ordering_metrics")
                has_error = verdict == "JUDGE_ERROR" or (
                    isinstance(eo_metrics, dict) and eo_metrics.get("status") == "error"
                )
                is_undecidable = verdict == "UNDECIDABLE"
                with state_lock:
                    processed_count += 1
                    if has_error:
                        eval_error_count += 1
                    else:
                        ok_completed += 1
                    if is_undecidable:
                        undecidable_count += 1

                if logger is not None:
                    if has_error:
                        err_reason = sanitize_log_text(
                            details.get("error_message")
                            or (eo_metrics.get("error_message") if isinstance(eo_metrics, dict) else "")
                            or details.get("reason")
                            or "evaluation error"
                        )
                        logger.log_event(
                            "eval_question_error",
                            {
                                "question_id": item_res["question_id"],
                                "metric_name": metric_name,
                                "verdict": verdict,
                                "error": err_reason,
                            },
                            level="WARNING",
                        )
                        logger.warning(
                            f"Eval error metric={metric_name} question={item_res['question_id']}: {err_reason}",
                            to_console=True,
                        )
                    else:
                        logger.debug(
                            f"Evaluated metric={metric_name} question={item_res['question_id']} score={item_res['score']}"
                        )

                active_progress.update_stage(
                    eval_task,
                    advance=0 if has_error else 1,
                    meta=_eval_meta(),
                    logger=logger,
                )
                return item_res

            if effective_workers <= 1 or len(question_args) <= 1:
                for args in question_args:
                    results.append(_run_eval_item(args))
            else:
                with ThreadPoolExecutor(max_workers=effective_workers) as executor:
                    futures = {
                        executor.submit(_run_eval_item, args): args[-1]
                        for args in question_args
                    }
                    for future in as_completed(futures):
                        results.append(future.result())
                results.sort(key=lambda r: r["_idx"])
            finished_normally = True
    finally:
        if has_on_retry:
            setattr(evaluator, "on_retry", prev_on_retry)
        if eval_task is not None:
            if not finished_normally:
                stage_status = "interrupted"
            elif eval_error_count > 0:
                stage_status = "completed_with_errors"
            else:
                stage_status = "completed"
            finish_parts: list[str] = []
            if eval_error_count > 0:
                finish_parts.append(f"err={eval_error_count}")
            if undecidable_count > 0:
                finish_parts.append(f"undec={undecidable_count}")
            if missing_count > 0:
                finish_parts.append(f"missing={missing_count}")
            remaining = max(0, total - processed_count)
            if remaining > 0:
                finish_parts.append(f"remaining={remaining}")
            active_progress.finish_stage(
                eval_task,
                status=stage_status,
                meta=" ".join(finish_parts),
                remove=remove_progress_on_finish,
                logger=logger,
            )
        if logger is not None:
            logger.attach_progress(None)
    return results


def _evaluate_one_question(
    evaluator: AnswerEvaluator,
    public_record: dict[str, Any],
    prediction_record: dict[str, Any],
    private_record: dict[str, Any],
    order_index: int,
) -> dict[str, Any]:
    question, prediction, gold = _rebuild_entities(
        public_record=public_record,
        prediction_record=prediction_record,
        private_record=private_record,
    )
    metric_result = evaluator.evaluate(question, prediction, gold)

    if (
        not isinstance(metric_result.score, (int, float))
        or isinstance(metric_result.score, bool)
        or not math.isfinite(float(metric_result.score))
    ):
        raise ConfigurationError("evaluator score must be a finite number")

    return {
        "_idx": order_index,
        "question_id": question.question_id,
        "conversation_id": question.conversation_id,
        "metric_name": metric_result.metric_name,
        "score": float(metric_result.score),
        "is_correct": metric_result.is_correct,
        "details": dict(metric_result.details),
        "category": question.category,
        "capability": (
            question.capability.value
            if hasattr(question.capability, "value")
            else question.capability
        ),
    }


def _rebuild_entities(
    *,
    public_record: dict[str, Any],
    prediction_record: dict[str, Any],
    private_record: dict[str, Any],
) -> tuple[Question, AnswerResult, GoldAnswerInfo]:
    question_id = _require_non_empty_string(
        public_record.get("question_id"), "question_id"
    )
    conversation_id = _require_non_empty_string(
        public_record.get("conversation_id"), "public question conversation_id"
    )
    if prediction_record.get("conversation_id") != conversation_id:
        raise ConfigurationError(
            f"prediction conversation_id mismatch for {question_id}"
        )
    if private_record.get("conversation_id") != conversation_id:
        raise ConfigurationError(
            f"private label conversation_id mismatch for {question_id}"
        )
    question_text = _require_non_empty_string(
        public_record.get("question_text"), "question_text"
    )
    question_time = public_record.get("question_time")
    prediction_answer = str(prediction_record.get("answer") or "")
    gold_answer = _require_non_empty_string(
        private_record.get("gold_answer"), "gold_answer"
    )
    raw_category = public_record.get("category")
    category = (
        str(raw_category).strip()
        if raw_category is not None and str(raw_category).strip()
        else None
    )
    raw_capability = public_record.get("capability")
    capability = (
        str(raw_capability).strip()
        if raw_capability is not None and str(raw_capability).strip()
        else None
    )

    question = Question(
        question_id=question_id,
        conversation_id=conversation_id,
        text=question_text,
        question_time=question_time,
        category=category,
        capability=capability,
        metadata=_ensure_dict(public_record.get("metadata")),
    )
    prediction = AnswerResult(
        conversation_id=conversation_id,
        question_id=question_id,
        answer=prediction_answer,
        metadata=_ensure_dict(prediction_record.get("metadata")),
    )
    gold = GoldAnswerInfo(
        question_id=question_id,
        answer=gold_answer,
        metadata=_ensure_dict(private_record.get("metadata")),
    )
    return question, prediction, gold


def _build_category_breakdown(
    score_records: list[dict[str, Any]],
    categories: dict[str, str],
) -> list[dict[str, Any]]:
    by_category: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in score_records:
        qid = record["question_id"]
        if qid in categories:
            by_category[categories[qid]].append(record)

    breakdown: list[dict[str, Any]] = []
    for cat in sorted(by_category):
        records = by_category[cat]
        stats = calculate_score_statistics(records)
        breakdown.append(
            {
                "category": cat,
                "question_count": stats["total_questions"],
                "mean_score": stats["overall_score"],
                **_public_score_fields(stats),
            }
        )
    return breakdown


def _build_event_ordering_summary(
    score_records: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """汇总 BEAM `event_ordering` 的对齐 F1、tau_norm 与 final_score，不混入主均分。"""
    valid_entries: list[dict[str, Any]] = []
    error_count = 0
    for record in score_records:
        details = record.get("details")
        if not isinstance(details, dict):
            continue
        eo = details.get("event_ordering_metrics")
        if not isinstance(eo, dict):
            continue
        if eo.get("status") == "error":
            error_count += 1
            continue
        if all(
            isinstance(eo.get(k), (int, float))
            for k in ("precision", "recall", "f1", "tau_norm", "final_score")
        ):
            valid_entries.append(eo)
    if not valid_entries and error_count == 0:
        return None

    def _avg(key: str) -> float | None:
        if not valid_entries:
            return None
        return sum(float(item[key]) for item in valid_entries) / len(valid_entries)

    return {
        "evaluated_questions": len(valid_entries),
        "error_count": error_count,
        "mean_precision": _avg("precision"),
        "mean_recall": _avg("recall"),
        "mean_f1": _avg("f1"),
        "mean_tau_norm": _avg("tau_norm"),
        "mean_final_score": _avg("final_score"),
        "note": (
            "BEAM compute_metrics.py::evaluate_event_ordering computes align P/R/F1, tau_norm "
            "(displayed in upstream report_results.py), and final_score=tau_norm*f1 alongside per-rubric llm_judge_score."
        ),
    }


def _public_score_fields(stats: dict[str, Any]) -> dict[str, Any]:
    return {
        "correct_count": stats["correct_count"],
        "partial_count": stats["partial_count"],
        "wrong_count": stats["wrong_count"],
        "missing_prediction_count": stats["missing_prediction_count"],
        "undecidable_count": stats["undecidable_count"],
        "judge_error_count": stats["judge_error_count"],
        "scored_questions": stats["scored_questions"],
        "scoring_coverage": stats["scoring_coverage"],
        "overall_score": stats["overall_score"],
        "conditional_score": stats["conditional_score"],
        "provisional": stats["provisional"],
    }


def _read_json_object(path: Path, *, payload_name: str) -> dict[str, Any]:
    if not path.exists():
        raise ConfigurationError(f"{payload_name} is missing: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigurationError(f"{payload_name} JSON is invalid") from exc
    if not isinstance(payload, dict):
        raise ConfigurationError(f"{payload_name} must be a JSON object: {path}")
    return payload


def _read_required_jsonl(path: Path, *, artifact_name: str) -> list[dict[str, Any]]:
    if not path.is_file():
        raise ConfigurationError(f"{artifact_name} is missing: {path}")
    records = read_jsonl(path)
    if not records:
        raise ConfigurationError(f"{artifact_name} is empty: {path}")
    return records


def _index_records(
    records: list[dict[str, Any]],
    *,
    source_path: Path,
    artifact_name: str,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    indexed: dict[str, dict[str, Any]] = {}
    ordered_ids: list[str] = []
    for record in records:
        qid = _require_non_empty_string(
            record.get("question_id"), f"{artifact_name} question_id"
        )
        if qid in indexed:
            raise ConfigurationError(
                f"{artifact_name} has duplicate question_id: {qid} in {source_path}"
            )
        indexed[qid] = record
        ordered_ids.append(qid)
    return indexed, ordered_ids


def _validate_matching_question_ids(
    *,
    public_by_id: dict[str, dict[str, Any]],
    prediction_by_id: dict[str, dict[str, Any]],
    private_by_id: dict[str, dict[str, Any]],
) -> None:
    public_ids = set(public_by_id)
    prediction_ids = set(prediction_by_id)
    private_ids = set(private_by_id)
    if public_ids != private_ids:
        raise ConfigurationError(
            "public question and private label id sets do not match"
        )
    if not prediction_ids.issubset(public_ids):
        extra = prediction_ids - public_ids
        raise ConfigurationError(
            f"prediction contains question ids not in public questions: {sorted(extra)}"
        )


def _require_non_empty_string(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{field_name} is required")
    return value


def _ensure_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigurationError("artifact metadata must be a JSON object")
    return dict(value)


__all__ = ["EvaluationRunSummary", "calculate_score_statistics", "run_artifact_evaluation"]
