"""实验产物早期落盘、离线重答/重评、原生报告与融合聚合回归测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from memory_benchmark.__main__ import main as cli_main
from memory_benchmark.core import (
    ConfigurationError,
    Conversation,
    Dataset,
    GoldAnswerInfo,
    MemoryProvider,
    Question,
    Result,
    RetrievePayload,
    Session,
    Turn,
    UnifiedCapability,
    load_app_config,
    load_suite_config,
)
from memory_benchmark.evaluators import create_evaluator
from memory_benchmark.readers import FakeAnswerLLMClient, FrameworkAnswerReader
from memory_benchmark.reporting import aggregate_suite_runs, build_native_report
from memory_benchmark.runners.evaluation import run_artifact_evaluation
from memory_benchmark.runners.prediction import (
    PredictionRunPolicy,
    run_offline_answer,
    run_predictions,
)
from memory_benchmark.storage import (
    ExperimentPaths,
    RunContext,
    atomic_write_json,
    atomic_write_jsonl,
    file_sha256,
    read_jsonl,
)

pytestmark = pytest.mark.integration


def _write_synthetic_formal_run(
    root: Path,
    bench_name: str,
    rows: list[tuple[str, str | None, str | None, float, str | None]],
    *,
    variant_override: str | None = None,
    declared_method: str = "test-mem",
    declared_version: str = "v1.0",
    provider_method: str = "http",
    is_smoke: bool = False,
    is_mock: bool = False,
    truncated: bool = False,
    status: str = "completed",
    failed_conversations: int = 0,
    answer_model: str = "gpt-4o-mini",
    judge_model: str = "gpt-4o-mini",
    judge_temperature: float | None = None,
    answer_prompt_sha256: str | None = None,
    judge_prompt_sha256: str | None = None,
    stale_eval_sha: bool = False,
    missing_predictions_count: int = 0,
) -> Path:
    """构造合规合成单基准产物（零外部 API），用于验证融合均分、协议兼容与拒绝不合规输入。"""
    app_cfg = load_app_config(".")
    suite_cfg = load_suite_config(".")
    prof = app_cfg.profile(bench_name)
    spec = suite_cfg.benchmarks[bench_name]

    run_id = f"formal_{bench_name}_{declared_version}"
    run_dir = root / "outputs" / run_id
    paths = ExperimentPaths.create(run_dir)

    variant = variant_override or spec.variant
    metric = spec.primary_metric
    snap = prof.protocol_snapshot()
    snap["answer_llm"]["model"] = answer_model
    snap["judge_llm"]["model"] = judge_model
    if judge_temperature is not None:
        snap["judge_llm"]["temperature"] = judge_temperature
    if answer_prompt_sha256 is not None:
        snap["answer_prompt_sha256"] = answer_prompt_sha256
    if judge_prompt_sha256 is not None:
        snap["judge_prompt_sha256"] = judge_prompt_sha256

    baseline = app_cfg.shared_protocol_baseline()
    baseline["answer_llm"]["model"] = answer_model
    baseline["judge_llm"]["model"] = judge_model

    public_rows, private_rows, pred_rows, prompt_rows, score_rows = [], [], [], [], []
    missing_seen = undecidable_seen = judge_error_seen = 0

    for idx, (qid, category, cap, score, tag) in enumerate(rows):
        cid = f"conv-{bench_name}-{idx}"
        public_rows.append(
            {
                "question_id": qid,
                "conversation_id": cid,
                "question_text": f"Question {qid}?",
                "question_time": None,
                "category": category,
                "capability": cap,
                "options": {},
                "after_session_id": None,
                "metadata": {},
            }
        )
        private_rows.append(
            {"question_id": qid, "conversation_id": cid, "gold_answer": "gold", "metadata": {}}
        )
        if tag == "missing_prediction":
            missing_seen += 1
            details = {"status": "missing_prediction"}
            is_correct = False
        else:
            pred_rows.append(
                {
                    "question_id": qid,
                    "conversation_id": cid,
                    "answer": "pred",
                    "metadata": {
                        "retrieve_latency_ms": 12.0,
                        "retrieved_context_tokens": 25,
                        "answer_usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
                    },
                }
            )
            prompt_rows.append(
                {
                    "question_id": qid,
                    "conversation_id": cid,
                    "formatted_memory": "context memory",
                    "retrieve_latency_ms": 12.0,
                    "retrieved_context_tokens": 25,
                    "answer_prompt": "prompt",
                }
            )
            details = {}
            if tag is not None:
                details["verdict"] = tag
                if tag == "UNDECIDABLE":
                    undecidable_seen += 1
                    details["needs_human_review"] = True
                    details["exclude_from_scorable_mean"] = True
                elif tag == "JUDGE_ERROR":
                    judge_error_seen += 1
                    details["needs_human_review"] = True
                    details["exclude_from_scorable_mean"] = True
            is_correct = None if tag in {"UNDECIDABLE", "JUDGE_ERROR"} else (score >= 1.0)

        score_rows.append(
            {
                "question_id": qid,
                "conversation_id": cid,
                "metric_name": metric,
                "score": float(score),
                "is_correct": is_correct,
                "category": category,
                "capability": cap,
                "details": details,
            }
        )

    atomic_write_jsonl(paths.public_questions_path, public_rows)
    atomic_write_jsonl(paths.evaluator_private_labels_path, private_rows)
    atomic_write_jsonl(paths.method_predictions_path, pred_rows)
    atomic_write_jsonl(paths.answer_prompts_path, prompt_rows)
    atomic_write_jsonl(paths.metric_scores_path(metric), score_rows)

    pred_sha = file_sha256(paths.method_predictions_path)
    eval_pred_sha = "stale-mismatch-sha" if stale_eval_sha else pred_sha

    eval_proto: dict[str, object] = {
        "metric_name": metric,
        "evaluator_class": "LLMJudgeEvaluator" if metric == "llm_judge" else "ExactMatchEvaluator",
        "deterministic": metric != "llm_judge",
        "is_mock_judge": False,
    }
    if metric == "llm_judge":
        eval_proto["evaluator_mode"] = "rubric" if bench_name == "beam" else "binary"
        eval_proto["judge_llm"] = dict(snap["judge_llm"])
        eval_proto["judge_prompt_sha256"] = snap["judge_prompt_sha256"]

    atomic_write_json(
        paths.metric_summary_path(metric),
        {
            "run_id": run_id,
            "benchmark_name": bench_name,
            "metric_name": metric,
            "total_questions": len(rows),
            "missing_questions": missing_seen or missing_predictions_count,
            "undecidable_count": undecidable_seen,
            "judge_error_count": judge_error_seen,
            "provisional": bool(undecidable_seen or judge_error_seen),
            "prediction_file_sha256": eval_pred_sha,
            "evaluation_protocol": eval_proto,
        },
    )
    atomic_write_json(
        paths.summary_path,
        {
            "run_id": run_id,
            "dataset_name": bench_name,
            "efficiency_metrics": {
                "total_ingest_latency_ms": 20.0,
                "mean_retrieve_latency_ms": 12.0,
                "mean_retrieved_context_tokens": 25.0,
            },
        },
    )
    atomic_write_json(
        paths.manifest_path,
        {
            "run_id": run_id,
            "run_mode": "run",
            "status": status,
            "benchmark_name": bench_name,
            "benchmark_variant": variant,
            "streaming": spec.streaming,
            "method_name": provider_method,
            "model_name": answer_model,
            "is_smoke": is_smoke,
            "is_mock": is_mock,
            "dataset_was_truncated": truncated,
            "expected_conversations": len(rows),
            "completed_conversations": len(rows) - failed_conversations,
            "failed_conversations": failed_conversations,
            "expected_questions": len(rows),
            "completed_questions": len(pred_rows),
            "question_set_sha256": f"qsha-{bench_name}",
            "prediction_file_sha256": pred_sha,
            "memory_server": {
                "provider_method": provider_method,
                "declared_method": declared_method,
                "declared_version": declared_version,
            },
            "shared_protocol": {
                "protocol_version": "1.0",
                "shared_global": baseline,
                "benchmark_profile": snap,
            },
            "stages": {
                "eval": {metric: {"prediction_file_sha256": eval_pred_sha, "evaluation_protocol": eval_proto}},
            },
        },
    )
    return run_dir


def test_early_per_conversation_persistence_survives_mid_run_failure(tmp_path: Path) -> None:
    observed_flushed_before_c2: list[int] = []
    run_ctx = RunContext.create("early-persist", "locomo", "http", "fake", tmp_path / "outputs")
    paths = ExperimentPaths.create(run_ctx.run_dir)

    class _MidFailProvider(MemoryProvider):
        method_name = "http"

        def ingest(self, request):
            if "c2" in request.isolation_key:
                observed_flushed_before_c2.append(len(read_jsonl(paths.method_predictions_path)))
                raise RuntimeError("simulated mid-run crash on c2")
            return Result.ok(latency_ms=2.0)

        def retrieve(self, request):
            return Result.ok(RetrievePayload(formatted_memory="Paris"), latency_ms=3.0)

    ds = Dataset(
        dataset_name="locomo",
        conversations=[
            Conversation(
                conversation_id="c1",
                sessions=[Session(session_id="s1", turns=[Turn("t1", "Alice", "Paris")])],
                questions=[Question(question_id="q1", conversation_id="c1", text="Where?")],
                gold_answers={"q1": GoldAnswerInfo("q1", "Paris")},
            ),
            Conversation(
                conversation_id="c2",
                sessions=[Session(session_id="s1", turns=[Turn("t1", "Bob", "London")])],
                questions=[Question(question_id="q2", conversation_id="c2", text="Where?")],
                gold_answers={"q2": GoldAnswerInfo("q2", "London")},
            ),
        ],
    )

    summary = run_predictions(
        ds,
        _MidFailProvider(),
        run_ctx,
        policy=PredictionRunPolicy(max_workers=1),
        answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("Paris")),
    )
    assert observed_flushed_before_c2 == [1]
    assert summary.completed_conversations == 1
    assert summary.failed_conversations == 1
    assert [r["question_id"] for r in read_jsonl(paths.method_predictions_path)] == ["q1"]
    assert json.loads(paths.manifest_path.read_text(encoding="utf-8"))["status"] == "completed_with_failures"


def test_offline_answer_and_eval_update_stage_snapshots_and_flag_stale_scores(tmp_path: Path) -> None:
    ds = Dataset(
        dataset_name="locomo",
        conversations=[
            Conversation(
                conversation_id="c1",
                sessions=[Session(session_id="s1", turns=[Turn("t1", "Alice", "Drinks matcha")])],
                questions=[
                    Question(
                        question_id="q1",
                        conversation_id="c1",
                        text="What does Alice drink?",
                        category="4",
                        capability=UnifiedCapability.FACT_RECALL,
                    )
                ],
                gold_answers={"q1": GoldAnswerInfo("q1", "matcha")},
            )
        ],
    )
    calls = {"ingest": 0, "retrieve": 0}

    class _CountingProvider(MemoryProvider):
        method_name = "http"

        def ingest(self, request):
            calls["ingest"] += 1
            return Result.ok(latency_ms=1.0)

        def retrieve(self, request):
            calls["retrieve"] += 1
            return Result.ok(RetrievePayload(formatted_memory="Alice drinks matcha."), latency_ms=2.0)

    run_ctx = RunContext.create("offline-reuse", "locomo", "http", "initial-model", tmp_path / "outputs")
    run_predictions(ds, _CountingProvider(), run_ctx, answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("coffee")))
    run_artifact_evaluation(run_ctx.run_dir, create_evaluator("f1", benchmark_name="locomo"))
    paths = ExperimentPaths.create(run_ctx.run_dir)
    old_pred_sha = json.loads(paths.metric_summary_path("f1").read_text(encoding="utf-8"))["prediction_file_sha256"]

    off_summary = run_offline_answer(
        run_ctx.run_dir,
        FrameworkAnswerReader(client=FakeAnswerLLMClient("matcha")),
        answer_protocol_snapshot={"answer_llm": {"model": "better-offline-model", "temperature": 0.0}, "answer_prompt_sha256": "new-sha"},
    )
    assert calls == {"ingest": 1, "retrieve": 1}
    assert off_summary.completed_questions == 1
    manifest = json.loads(paths.manifest_path.read_text(encoding="utf-8"))
    assert manifest["prediction_file_sha256"] != old_pred_sha
    assert manifest["stages"]["answer"]["offline"] is True
    assert manifest["stages"]["answer"]["answer_llm"]["model"] == "better-offline-model"

    custom_judge = create_evaluator(
        "llm_judge",
        benchmark_name="locomo",
        completion_fn=lambda **_: '{"reason": "exact match", "verdict": "CORRECT"}',
        overrides={"llm": {"judge": {"model": "custom-offline-judge", "temperature": 0.2}}},
    )
    run_artifact_evaluation(run_ctx.run_dir, custom_judge, expected_benchmark="locomo")
    manifest_after_eval = json.loads(paths.manifest_path.read_text(encoding="utf-8"))
    eval_stage = manifest_after_eval["stages"]["eval"]["llm_judge"]
    assert eval_stage["evaluation_protocol"]["judge_llm"]["model"] == "custom-offline-judge"
    assert eval_stage["evaluation_protocol"]["judge_llm"]["temperature"] == 0.2

    native = build_native_report(run_ctx.run_dir, metric_name="llm_judge")
    assert native["scores"]["overall_score"] == 1.0
    assert paths.native_report_path("llm_judge").is_file()


def test_ingest_only_blocks_offline_answer_and_query_checks_ingest_consistency(tmp_path: Path) -> None:
    ds = Dataset(
        dataset_name="locomo",
        conversations=[
            Conversation(
                conversation_id="c1",
                sessions=[Session(session_id="s1", turns=[Turn("t1", "Alice", "hi")])],
                questions=[Question(question_id="q1", conversation_id="c1", text="hi?")],
                gold_answers={"q1": GoldAnswerInfo("q1", "hi")},
            )
        ],
    )
    changed_ds = Dataset(
        dataset_name="locomo",
        conversations=[
            Conversation(
                conversation_id="c1",
                sessions=[Session(session_id="s1", turns=[Turn("t1", "Alice", "hi")])],
                questions=[Question(question_id="q1", conversation_id="c1", text="changed question?")],
                gold_answers={"q1": GoldAnswerInfo("q1", "hi")},
            )
        ],
    )

    class _OkProvider(MemoryProvider):
        method_name = "http"

        def ingest(self, request):
            return Result.ok(latency_ms=1.0)

        def retrieve(self, request):
            return Result.ok(RetrievePayload(formatted_memory="hi"), latency_ms=1.0)

    ingest_ctx = RunContext.create("only-ingest", "locomo", "http", "none", tmp_path / "outputs")
    run_predictions(ds, _OkProvider(), ingest_ctx, policy=PredictionRunPolicy(skip_retrieval=True))

    with pytest.raises(ConfigurationError, match="answer_prompts"):
        run_offline_answer(ingest_ctx.run_dir, FrameworkAnswerReader(client=FakeAnswerLLMClient("ok")))

    with pytest.raises(ConfigurationError, match="question set differs"):
        run_predictions(
            changed_ds,
            _OkProvider(),
            ingest_ctx,
            policy=PredictionRunPolicy(skip_ingest=True),
            answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("ok")),
        )

    fresh_ctx = RunContext.create("missing-ingest", "locomo", "http", "fake", tmp_path / "outputs")
    with pytest.raises(ConfigurationError, match="prior ingest"):
        run_predictions(ds, _OkProvider(), fresh_ctx, policy=PredictionRunPolicy(skip_ingest=True))


def test_fusion_micro_average_math_unequal_counts_and_six_capability_filter(tmp_path: Path) -> None:
    run_dirs = [
        _write_synthetic_formal_run(
            tmp_path,
            "locomo",
            [
                ("l1", "4", "fact_recall", 1.0, "CORRECT"),
                ("l2", "1", "multi_hop", 0.0, "WRONG"),
                ("l3", "2", "temporal", 1.0, "CORRECT"),
                ("l4", "3", None, 0.0, "WRONG"),
            ],
        ),
        _write_synthetic_formal_run(
            tmp_path,
            "longmemeval",
            [
                ("e1", "single-session-user", "fact_recall", 1.0, "CORRECT"),
                ("e2", "multi-session", "multi_hop", 1.0, "CORRECT"),
                ("e3", "temporal-reasoning", "temporal", 1.0, "CORRECT"),
                ("e4", "knowledge-update", "memory_update", 1.0, "CORRECT"),
                ("e5", "single-session-preference", "preference", 0.0, "WRONG"),
                ("e6", "single-session-user", "abstention", 0.0, "WRONG"),
            ],
        ),
        _write_synthetic_formal_run(
            tmp_path,
            "beam",
            [
                ("b1", "event_ordering", "temporal", 0.5, "PARTIAL"),
                ("b2", "preference_following", "preference", 1.0, "CORRECT"),
                ("b3", "summarization", None, 0.0, "WRONG"),
            ],
        ),
        _write_synthetic_formal_run(
            tmp_path,
            "membench",
            [
                ("m1", "simple", "fact_recall", 1.0, None),
                ("m2", "aggregative", "multi_hop", 1.0, None),
                ("m3", "knowledge_update", "memory_update", 0.0, None),
                ("m4", "comparative", "fact_recall", 0.0, None),
                ("m5", "highlevel", None, 1.0, None),
            ],
        ),
        _write_synthetic_formal_run(
            tmp_path,
            "halumem",
            [
                ("h1", "Memory Boundary", "abstention", 0.0, "WRONG"),
                ("h2", "Memory Conflict", None, 1.0, "CORRECT"),
            ],
        ),
    ]

    report = aggregate_suite_runs(run_dirs, project_root=".")
    assert report["formal_eligible"] is True
    assert report["provisional"] is False
    assert report["overall_micro_score"] == pytest.approx(9.5 / 16.0)
    assert report["overall_micro_score"] != pytest.approx((2 / 3 + 4 / 6 + 1.5 / 2 + 2 / 4 + 0.0) / 5.0)
    assert report["question_counts"]["total_native_questions"] == 20
    assert report["question_counts"]["excluded_unmapped_questions"] == 4
    assert report["question_counts"]["expected_mapped_questions"] == 16

    caps = {c["capability"]: c for c in report["six_capabilities"]}
    assert caps["fact_recall"]["micro_score"] == pytest.approx(3.0 / 4.0)
    assert caps["multi_hop"]["micro_score"] == pytest.approx(2.0 / 3.0)
    assert caps["temporal"]["micro_score"] == pytest.approx(2.5 / 3.0)
    assert caps["memory_update"]["micro_score"] == pytest.approx(1.0 / 2.0)
    assert caps["preference"]["micro_score"] == pytest.approx(1.0 / 2.0)
    assert caps["abstention"]["micro_score"] == pytest.approx(0.0 / 2.0)

    out_file = tmp_path / "fusion_cli.json"
    assert cli_main(["aggregate", "--runs", *[str(d) for d in run_dirs], "--output", str(out_file)]) == 0
    assert json.loads(out_file.read_text(encoding="utf-8"))["overall_micro_score"] == pytest.approx(9.5 / 16.0)


@pytest.mark.parametrize(
    ("mutate_bench", "kwargs", "expected_match"),
    [
        ("locomo", {"is_smoke": True}, "smoke"),
        ("locomo", {"is_mock": True}, "mock"),
        ("beam", {"truncated": True}, "truncated"),
        ("membench", {"variant_override": "10_20k"}, "variant"),
        ("halumem", {"status": "completed_with_failures", "failed_conversations": 1}, "incomplete"),
        ("locomo", {"answer_model": "gpt-4.1"}, "answer_llm"),
        ("beam", {"judge_model": "other-judge"}, "judge_llm"),
        ("locomo", {"judge_temperature": 0.7}, "judge_llm.temperature"),
        ("beam", {"answer_prompt_sha256": "tampered-prompt"}, "answer_prompt_sha256"),
        ("halumem", {"judge_prompt_sha256": "tampered-judge"}, "judge_prompt_sha256"),
        ("membench", {"declared_version": "v2.0"}, "declared_version"),
        ("locomo", {"stale_eval_sha": True}, "stale"),
    ],
)
def test_formal_aggregate_rejects_incompatible_inputs(
    tmp_path: Path,
    mutate_bench: str,
    kwargs: dict[str, object],
    expected_match: str,
) -> None:
    specs = {
        "locomo": [("l1", "4", "fact_recall", 1.0, "CORRECT")],
        "longmemeval": [("e1", "single-session-user", "fact_recall", 1.0, "CORRECT")],
        "beam": [("b1", "event_ordering", "temporal", 1.0, "CORRECT")],
        "membench": [("m1", "simple", "fact_recall", 1.0, None)],
        "halumem": [("h1", "Memory Boundary", "abstention", 1.0, "CORRECT")],
    }
    run_dirs = [
        _write_synthetic_formal_run(tmp_path, bench, rows, **(kwargs if bench == mutate_bench else {}))
        for bench, rows in specs.items()
    ]
    with pytest.raises(ConfigurationError, match=expected_match):
        aggregate_suite_runs(run_dirs, project_root=".", allow_diagnostic=False)


def test_duplicate_missing_undecidable_and_diagnostic_aggregation(tmp_path: Path) -> None:
    loco_dir = _write_synthetic_formal_run(
        tmp_path,
        "locomo",
        [
            ("q1", "4", "fact_recall", 1.0, "CORRECT"),
            ("q2", "4", "fact_recall", 0.0, "missing_prediction"),
            ("q3", "1", "multi_hop", 0.0, "UNDECIDABLE"),
        ],
    )
    with pytest.raises(ConfigurationError, match="missing required suite benchmarks"):
        aggregate_suite_runs([loco_dir], project_root=".", allow_diagnostic=False)

    diag = aggregate_suite_runs([loco_dir], project_root=".", allow_diagnostic=True)
    assert diag["formal_eligible"] is False
    assert diag["provisional"] is True
    assert diag["benchmarks_missing"] == ["longmemeval", "beam", "membench", "halumem"]
    assert diag["question_counts"]["scoring_coverage"] == pytest.approx(2.0 / 3.0)
    assert diag["overall_micro_score"] == pytest.approx(0.5)

    dup_dir = _write_synthetic_formal_run(
        tmp_path / "dup",
        "membench",
        [("same-id", "simple", "fact_recall", 1.0, None), ("same-id", "simple", "fact_recall", 0.0, None)],
    )
    with pytest.raises(ConfigurationError, match="Duplicate question"):
        aggregate_suite_runs([dup_dir], project_root=".", allow_diagnostic=True)


def test_longmemeval_native_report_includes_task_averaged_and_usage(tmp_path: Path) -> None:
    lme_dir = _write_synthetic_formal_run(
        tmp_path,
        "longmemeval",
        [
            ("q1", "single-session-user", "fact_recall", 1.0, "CORRECT"),
            ("q2", "single-session-user", "fact_recall", 1.0, "CORRECT"),
            ("q3", "temporal-reasoning", "temporal", 0.0, "WRONG"),
            ("q4", "single-session-user", "abstention", 0.0, "WRONG"),
        ],
    )
    native = build_native_report(lme_dir, metric_name="llm_judge")
    assert native["scores"]["overall_score"] == pytest.approx(0.5)
    assert native["scores"]["task_averaged_score"] == pytest.approx((2.0 / 3.0 + 0.0) / 2.0)
    assert native["efficiency_metrics"]["answer_llm_usage"]["total_tokens"] == 440
