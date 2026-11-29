"""实验产物早期落盘、离线重答/重评、原生报告与融合聚合回归测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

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
    compute_question_set_sha256_from_public_records,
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

_VALID_SIX_CAPS = {cap.value for cap in UnifiedCapability}


def _write_synthetic_formal_run(
    root: Path,
    bench_name: str,
    rows: list[tuple[str, str | None, str | None, float, str | None]],
    *,
    variant_override: str | None = None,
    streaming_override: bool | None = None,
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
    per_rubric_override: bool | None = None,
    compute_event_ordering_override: bool | None = None,
    stale_eval_sha: bool = False,
    tamper_disk_predictions: bool = False,
    drop_prompts: bool = False,
    tamper_public_question_sha: bool = False,
    event_ordering_error: bool = False,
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
    streaming_val = spec.streaming if streaming_override is None else streaming_override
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
            if bench_name == "beam" and category == "event_ordering":
                if event_ordering_error:
                    details["event_ordering_metrics"] = {
                        "status": "error",
                        "error_message": "simulated alignment failure",
                    }
                else:
                    details["event_ordering_metrics"] = {
                        "precision": 1.0,
                        "recall": 0.5,
                        "f1": 2.0 / 3.0,
                        "tau_norm": 1.0,
                        "final_score": 2.0 / 3.0,
                    }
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
    if not drop_prompts:
        atomic_write_jsonl(paths.answer_prompts_path, prompt_rows)
    atomic_write_jsonl(paths.metric_scores_path(metric), score_rows)

    qsha = (
        "tampered-public-qsha"
        if tamper_public_question_sha
        else compute_question_set_sha256_from_public_records(public_rows)
    )
    pred_sha = file_sha256(paths.method_predictions_path)
    eval_pred_sha = "stale-mismatch-sha" if stale_eval_sha else pred_sha

    if tamper_disk_predictions:
        tampered = [dict(r, answer="tampered-after-eval") for r in pred_rows]
        atomic_write_jsonl(paths.method_predictions_path, tampered)

    eval_proto: dict[str, object] = {
        "metric_name": metric,
        "evaluator_class": "LLMJudgeEvaluator" if metric == "llm_judge" else "ExactMatchEvaluator",
        "deterministic": metric != "llm_judge",
        "is_mock_judge": False,
    }
    if metric == "llm_judge":
        is_beam = bench_name == "beam"
        eval_proto["evaluator_mode"] = "rubric" if is_beam else "binary"
        eval_proto["per_rubric"] = is_beam if per_rubric_override is None else per_rubric_override
        eval_proto["compute_event_ordering"] = (
            is_beam if compute_event_ordering_override is None else compute_event_ordering_override
        )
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
            "streaming": streaming_val,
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
            "question_set_sha256": qsha,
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
                "answer": {
                    "answer_llm": dict(snap["answer_llm"]),
                    "answer_prompt_sha256": snap["answer_prompt_sha256"],
                },
                "eval": {metric: {"prediction_file_sha256": eval_pred_sha, "evaluation_protocol": eval_proto}},
            },
        },
    )
    return run_dir


def _write_test_suite_yaml(
    suite_file: Path,
    baseline_specs: dict[str, list[tuple[str, str | None, str | None, float, str | None]]],
) -> Path:
    """为合成测试构造匹配的临时 suite.yaml（不放宽正式默认 configs/suite.yaml）。"""
    base_suite = load_suite_config(".")
    payload: dict[str, object] = {
        "suite_name": "test_synthetic_suite",
        "protocol_version": base_suite.protocol_version,
        "score_scale": base_suite.score_scale,
        "aggregation": base_suite.aggregation,
        "capabilities": list(base_suite.capabilities),
        "benchmarks": {},
    }
    bench_map: dict[str, object] = {}
    for bench_name, spec in base_suite.benchmarks.items():
        rows = baseline_specs[bench_name]
        public_rows = [
            {
                "question_id": qid,
                "conversation_id": f"conv-{bench_name}-{idx}",
                "question_text": f"Question {qid}?",
                "question_time": None,
                "category": category,
                "capability": cap,
                "options": {},
                "after_session_id": None,
                "metadata": {},
            }
            for idx, (qid, category, cap, _, _) in enumerate(rows)
        ]
        bench_map[bench_name] = {
            "variant": spec.variant,
            "streaming": spec.streaming,
            "primary_metric": spec.primary_metric,
            "expected_native_questions": len(rows),
            "expected_mapped_questions": sum(
                1 for _, _, cap, _, _ in rows if cap is not None and cap in _VALID_SIX_CAPS
            ),
            "expected_question_set_sha256": compute_question_set_sha256_from_public_records(
                public_rows
            ),
        }
    payload["benchmarks"] = bench_map
    suite_file.parent.mkdir(parents=True, exist_ok=True)
    suite_file.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return suite_file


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


def test_ingest_only_blocks_offline_answer_and_query_checks_ingest_consistency(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ds = Dataset(
        dataset_name="membench",
        conversations=[
            Conversation(
                conversation_id="c1",
                sessions=[Session(session_id="s1", session_time="2025-01-01", turns=[Turn("t1", "Alice", "hi", turn_time="2025-01-01T10:00:00")])],
                questions=[Question(question_id="q1", conversation_id="c1", text="hi?", options={"A": "yes", "B": "no"})],
                gold_answers={"q1": GoldAnswerInfo("q1", "A")},
            )
        ],
    )
    changed_q_ds = Dataset(
        dataset_name="membench",
        conversations=[
            Conversation(
                conversation_id="c1",
                sessions=[Session(session_id="s1", session_time="2025-01-01", turns=[Turn("t1", "Alice", "hi", turn_time="2025-01-01T10:00:00")])],
                questions=[Question(question_id="q1", conversation_id="c1", text="changed question?", options={"A": "yes", "B": "no"})],
                gold_answers={"q1": GoldAnswerInfo("q1", "A")},
            )
        ],
    )
    changed_opt_ds = Dataset(
        dataset_name="membench",
        conversations=[
            Conversation(
                conversation_id="c1",
                sessions=[Session(session_id="s1", session_time="2025-01-01", turns=[Turn("t1", "Alice", "hi", turn_time="2025-01-01T10:00:00")])],
                questions=[Question(question_id="q1", conversation_id="c1", text="hi?", options={"A": "maybe", "B": "no"})],
                gold_answers={"q1": GoldAnswerInfo("q1", "A")},
            )
        ],
    )
    changed_turn_ds = Dataset(
        dataset_name="membench",
        conversations=[
            Conversation(
                conversation_id="c1",
                sessions=[Session(session_id="s1", session_time="2025-01-01", turns=[Turn("t1", "Alice", "edited history", turn_time="2025-01-01T10:00:00")])],
                questions=[Question(question_id="q1", conversation_id="c1", text="hi?", options={"A": "yes", "B": "no"})],
                gold_answers={"q1": GoldAnswerInfo("q1", "A")},
            )
        ],
    )

    class _OkProvider(MemoryProvider):
        method_name = "http"

        def ingest(self, request):
            return Result.ok(latency_ms=1.0)

        def retrieve(self, request):
            return Result.ok(RetrievePayload(formatted_memory="hi"), latency_ms=1.0)

    ingest_ctx = RunContext.create("only-ingest", "membench", "http", "none", tmp_path / "outputs")
    run_predictions(
        ds,
        _OkProvider(),
        ingest_ctx,
        policy=PredictionRunPolicy(skip_retrieval=True),
        manifest_extra={"server_url": "http://127.0.0.1:8001"},
        memory_server_meta={"declared_method": "my-mem", "declared_version": "v1.0"},
    )

    with pytest.raises(ConfigurationError, match="answer_prompts"):
        run_offline_answer(ingest_ctx.run_dir, FrameworkAnswerReader(client=FakeAnswerLLMClient("A")))

    for mutated_ds, err_pattern in (
        (changed_q_ds, "question set differs"),
        (changed_opt_ds, "question set differs"),
        (changed_turn_ds, "session/turn contents or timestamps differ"),
    ):
        with pytest.raises(ConfigurationError, match=err_pattern):
            run_predictions(
                mutated_ds,
                _OkProvider(),
                ingest_ctx,
                policy=PredictionRunPolicy(skip_ingest=True),
                answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("A")),
            )

    # 显式传入冲突 --server-method 拒绝复用
    with pytest.raises(ConfigurationError, match="server-method conflict"):
        run_predictions(
            ds,
            _OkProvider(),
            ingest_ctx,
            policy=PredictionRunPolicy(skip_ingest=True),
            answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("A")),
            memory_server_meta={"declared_method": "other-mem"},
        )

    # 省略声明时自动继承 ingest 时的 declared_method / declared_version
    run_predictions(
        ds,
        _OkProvider(),
        ingest_ctx,
        policy=PredictionRunPolicy(skip_ingest=True),
        answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("A")),
        memory_server_meta={"declared_method": None, "declared_version": None},
    )
    query_manifest = json.loads((ingest_ctx.run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert query_manifest["memory_server"]["declared_method"] == "my-mem"
    assert query_manifest["memory_server"]["declared_version"] == "v1.0"

    # CLI query 在 --server-url 变更时向 stderr 打印警示而不阻断
    assert cli_main(["ingest", "--smoke", "-b", "locomo", "-m", "mock", "-u", "http://127.0.0.1:8111", "--server-method", "cli-mem", "--server-version", "v2", "--run-id", "url_warn_run", "--project-root", str(tmp_path)]) == 0
    assert cli_main(["query", "--smoke", "-b", "locomo", "-m", "mock", "--mock-llm", "-u", "http://127.0.0.1:8222", "--run-id", "url_warn_run", "--project-root", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert "--server-url" in captured.err and "8111" in captured.err and "8222" in captured.err
    cli_query_manifest = json.loads((tmp_path / "outputs" / "url_warn_run" / "manifest.json").read_text(encoding="utf-8"))
    assert cli_query_manifest["memory_server"]["declared_method"] == "cli-mem"
    assert cli_query_manifest["memory_server"]["declared_version"] == "v2"

    fresh_ctx = RunContext.create("missing-ingest", "membench", "http", "fake", tmp_path / "outputs")
    with pytest.raises(ConfigurationError, match="prior ingest"):
        run_predictions(ds, _OkProvider(), fresh_ctx, policy=PredictionRunPolicy(skip_ingest=True))


def test_fusion_micro_average_math_unequal_counts_and_six_capability_filter(tmp_path: Path) -> None:
    specs: dict[str, list[tuple[str, str | None, str | None, float, str | None]]] = {
        "locomo": [
            ("l1", "4", "fact_recall", 1.0, "CORRECT"),
            ("l2", "1", "multi_hop", 0.0, "WRONG"),
            ("l3", "2", "temporal", 1.0, "CORRECT"),
            ("l4", "3", None, 0.0, "WRONG"),
        ],
        "longmemeval": [
            ("e1", "single-session-user", "fact_recall", 1.0, "CORRECT"),
            ("e2", "multi-session", "multi_hop", 1.0, "CORRECT"),
            ("e3", "temporal-reasoning", "temporal", 1.0, "CORRECT"),
            ("e4", "knowledge-update", "memory_update", 1.0, "CORRECT"),
            ("e5", "single-session-preference", "preference", 0.0, "WRONG"),
            ("e6", "single-session-user", "abstention", 0.0, "WRONG"),
        ],
        "beam": [
            ("b1", "event_ordering", "temporal", 0.5, "PARTIAL"),
            ("b2", "preference_following", "preference", 1.0, "CORRECT"),
            ("b3", "summarization", None, 0.0, "WRONG"),
        ],
        "membench": [
            ("m1", "simple", "fact_recall", 1.0, None),
            ("m2", "aggregative", "multi_hop", 1.0, None),
            ("m3", "knowledge_update", "memory_update", 0.0, None),
            ("m4", "comparative", "fact_recall", 0.0, None),
            ("m5", "highlevel", None, 1.0, None),
        ],
        "halumem": [
            ("h1", "Memory Boundary", "abstention", 0.0, "WRONG"),
            ("h2", "Memory Conflict", None, 1.0, "CORRECT"),
        ],
    }
    run_dirs = [_write_synthetic_formal_run(tmp_path, bench, rows) for bench, rows in specs.items()]

    # 默认官方 configs/suite.yaml 强校验必须拒绝仅含 20 题的小合成集
    with pytest.raises(ConfigurationError, match="suite expected|suite contract"):
        aggregate_suite_runs(run_dirs, project_root=".")

    # 传入匹配当前测试数据集的 suite_path 后可正式完成 6 类等权微平均聚合并通过 CLI 校验
    test_suite = _write_test_suite_yaml(tmp_path / "configs" / "suite.yaml", specs)
    report = aggregate_suite_runs(run_dirs, project_root=".", suite_path=test_suite)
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
    assert (
        cli_main(
            [
                "aggregate",
                "--project-root",
                str(tmp_path),
                "--runs",
                *[str(d) for d in run_dirs],
                "--output",
                str(out_file),
            ]
        )
        == 0
    )
    assert json.loads(out_file.read_text(encoding="utf-8"))["overall_micro_score"] == pytest.approx(9.5 / 16.0)


@pytest.mark.parametrize(
    ("mutate_bench", "kwargs", "expected_match"),
    [
        ("locomo", {"is_smoke": True}, "smoke"),
        ("locomo", {"is_mock": True}, "mock"),
        ("beam", {"truncated": True}, "truncated"),
        ("membench", {"variant_override": "10_20k"}, "variant"),
        ("longmemeval", {"streaming_override": True}, "streaming"),
        ("halumem", {"status": "completed_with_failures", "failed_conversations": 1}, "incomplete"),
        ("locomo", {"answer_model": "gpt-4.1"}, "answer_llm"),
        ("beam", {"judge_model": "other-judge"}, "judge_llm"),
        ("locomo", {"judge_temperature": 0.7}, "judge_llm.temperature"),
        ("beam", {"answer_prompt_sha256": "tampered-prompt"}, "answer_prompt_sha256"),
        ("halumem", {"judge_prompt_sha256": "tampered-judge"}, "judge_prompt_sha256"),
        ("beam", {"per_rubric_override": False}, "per_rubric"),
        ("beam", {"compute_event_ordering_override": False}, "compute_event_ordering"),
        ("membench", {"declared_version": "v2.0"}, "declared_version"),
        ("locomo", {"declared_method": "undeclared", "declared_version": "undeclared"}, "undeclared"),
        ("locomo", {"stale_eval_sha": True}, "stale"),
        ("locomo", {"tamper_disk_predictions": True}, "stale"),
        ("locomo", {"drop_prompts": True}, "answer_prompts"),
        ("locomo", {"tamper_public_question_sha": True}, "public_questions.jsonl SHA-256"),
        ("beam", {"event_ordering_error": True}, "event_ordering alignment"),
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
    test_suite = _write_test_suite_yaml(tmp_path / "suite.yaml", specs)
    run_dirs = [
        _write_synthetic_formal_run(tmp_path, bench, rows, **(kwargs if bench == mutate_bench else {}))
        for bench, rows in specs.items()
    ]
    with pytest.raises(ConfigurationError, match=expected_match):
        aggregate_suite_runs(run_dirs, project_root=".", allow_diagnostic=False, suite_path=test_suite)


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


def test_native_reports_exclude_six_capabilities_and_surface_official_metrics(tmp_path: Path) -> None:
    lme_dir = _write_synthetic_formal_run(
        tmp_path,
        "longmemeval",
        [
            ("q1", "single-session-user", "fact_recall", 1.0, "CORRECT"),
            ("q2", "single-session-user", "fact_recall", 1.0, "CORRECT"),
            ("q3", "temporal-reasoning", "temporal", 0.0, "WRONG"),
            ("q4_abs", "single-session-user", "abstention", 0.0, "WRONG"),
        ],
    )
    native = build_native_report(lme_dir, metric_name="llm_judge")
    assert "six_capability_breakdown" not in native
    assert "mapped_six_capability_count" not in native["question_counts"]
    assert "unmapped_count" not in native["question_counts"]
    assert native["scores"]["overall_score"] == pytest.approx(0.5)
    assert native["scores"]["task_averaged_score"] == pytest.approx((2.0 / 3.0 + 0.0) / 2.0)
    assert native["scores"]["abstention_accuracy"] == pytest.approx(0.0)
    assert native["efficiency_metrics"]["answer_llm_usage"]["total_tokens"] == 440

    beam_dir = _write_synthetic_formal_run(
        tmp_path,
        "beam",
        [
            ("b1", "event_ordering", "temporal", 0.5, "PARTIAL"),
            ("b2", "information_extraction", "fact_recall", 1.0, "CORRECT"),
        ],
    )
    beam_native = build_native_report(beam_dir, metric_name="llm_judge")
    assert "six_capability_breakdown" not in beam_native
    assert beam_native["provisional"] is False
    assert beam_native["question_counts"]["event_ordering_error_count"] == 0
    assert beam_native["scores"]["overall_score"] == pytest.approx(0.75)
    eo = beam_native["scores"]["event_ordering_metrics"]
    assert eo["evaluated_questions"] == 1
    assert eo["mean_tau_norm"] == pytest.approx(1.0)
    assert eo["mean_f1"] == pytest.approx(2.0 / 3.0)

    beam_err_dir = _write_synthetic_formal_run(
        tmp_path / "eo_err",
        "beam",
        [
            ("b1", "event_ordering", "temporal", 0.5, "PARTIAL"),
            ("b2", "information_extraction", "fact_recall", 1.0, "CORRECT"),
        ],
        event_ordering_error=True,
    )
    beam_err_native = build_native_report(beam_err_dir, metric_name="llm_judge")
    assert beam_err_native["provisional"] is True
    assert beam_err_native["formal_eligible"] is False
    assert beam_err_native["question_counts"]["event_ordering_error_count"] == 1
    assert beam_err_native["scores"]["event_ordering_metrics"]["error_count"] == 1


def test_static_ingest_resume_guards_and_cli_rejection(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验证静态 ingest --resume 对流式、已完成、非 ingest、下游已存在与指纹/声明冲突的拒绝语义。"""
    ds = Dataset(
        dataset_name="membench",
        conversations=[
            Conversation(
                conversation_id="c1",
                sessions=[Session(session_id="s1", session_time="2025-01-01", turns=[Turn("t1", "Alice", "first")])],
                questions=[Question(question_id="q1", conversation_id="c1", text="q1?", options={"A": "yes", "B": "no"})],
                gold_answers={"q1": GoldAnswerInfo("q1", "A")},
            ),
            Conversation(
                conversation_id="c2",
                sessions=[Session(session_id="s2", session_time="2025-01-02", turns=[Turn("t2", "Bob", "fail_here")])],
                questions=[Question(question_id="q2", conversation_id="c2", text="q2?", options={"A": "yes", "B": "no"})],
                gold_answers={"q2": GoldAnswerInfo("q2", "A")},
            ),
        ],
    )
    changed_ds = Dataset(
        dataset_name="membench",
        conversations=[
            ds.conversations[0],
            Conversation(
                conversation_id="c2",
                sessions=[Session(session_id="s2", session_time="2025-01-02", turns=[Turn("t2", "Bob", "mutated text")])],
                questions=ds.conversations[1].questions,
                gold_answers=ds.conversations[1].gold_answers,
            ),
        ],
    )

    state = {"fail": True, "ingested": [], "seen": set()}

    class _ReplayProvider(MemoryProvider):
        method_name = "http"

        def ingest(self, request):
            if state["fail"] and request.session_id == "s2":
                return Result.fail(500, "simulated s2 ingest error")
            key = (request.isolation_key, request.session_id)
            if key in state["seen"]:
                return Result.ok(message="already processed", latency_ms=0.5)
            state["seen"].add(key)
            state["ingested"].append(key)
            return Result.ok(latency_ms=2.0)

        def retrieve(self, request):
            return Result.ok(RetrievePayload(formatted_memory="ctx"), latency_ms=1.0)

    provider = _ReplayProvider()
    partial_ctx = RunContext.create("partial-ingest", "membench", "http", "none", tmp_path / "outputs")
    partial_summary = run_predictions(
        ds,
        provider,
        partial_ctx,
        policy=PredictionRunPolicy(skip_retrieval=True),
        manifest_extra={"server_url": "http://127.0.0.1:8002"},
        memory_server_meta={"declared_method": "mem0", "declared_version": "2.0.4-oss"},
    )
    assert partial_summary.completed_conversations == 1
    assert partial_summary.failed_conversations == 1
    assert state["ingested"] == [("partial-ingest_c1", "s1")]

    # 未恢复完成前 query 必须拒绝
    with pytest.raises(ConfigurationError, match="prior ingest stage status is 'completed_with_failures'"):
        run_predictions(
            ds,
            provider,
            partial_ctx,
            policy=PredictionRunPolicy(skip_ingest=True),
            answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("A")),
        )

    # 指纹变更或 --server-method 冲突必须拒绝 resume
    with pytest.raises(ConfigurationError, match="session/turn contents or timestamps differ"):
        run_predictions(
            changed_ds,
            provider,
            partial_ctx,
            policy=PredictionRunPolicy(skip_retrieval=True, resume_ingest=True),
        )
    with pytest.raises(ConfigurationError, match="server-method conflict"):
        run_predictions(
            ds,
            provider,
            partial_ctx,
            policy=PredictionRunPolicy(skip_retrieval=True, resume_ingest=True),
            memory_server_meta={"declared_method": "other-mem"},
        )

    # 策略互斥：resume_ingest 不能与 skip_ingest 或 skip_retrieval=False 混用
    with pytest.raises(ConfigurationError, match="resume_ingest"):
        PredictionRunPolicy(skip_ingest=True, skip_retrieval=True, resume_ingest=True)
    with pytest.raises(ConfigurationError, match="resume_ingest"):
        PredictionRunPolicy(skip_ingest=False, skip_retrieval=False, resume_ingest=True)

    # CLI 拒绝缺少 --run-id、不存在目录、HaluMem 与非 ingest 子命令使用 --resume
    assert cli_main(["ingest", "--resume", "-b", "locomo", "--smoke", "--project-root", str(tmp_path)]) == 2
    assert cli_main(["ingest", "--resume", "-b", "locomo", "--smoke", "--run-id", "missing_dir", "--project-root", str(tmp_path)]) == 2
    assert not (tmp_path / "outputs" / "missing_dir").exists()
    assert cli_main(["ingest", "--resume", "-b", "halumem", "--smoke", "--run-id", "partial-ingest", "--project-root", str(tmp_path)]) == 2
    with pytest.raises(SystemExit):
        cli_main(["query", "--resume", "-b", "locomo", "--smoke", "--run-id", "partial-ingest"])
    with pytest.raises(SystemExit):
        cli_main(["run", "--resume", "-b", "locomo", "--smoke"])

    # 正常恢复（按原顺重发所有会话；服务端去重已成功 s1，仅补入 s2）
    state["fail"] = False
    resumed_summary = run_predictions(
        ds,
        provider,
        partial_ctx,
        policy=PredictionRunPolicy(skip_retrieval=True, resume_ingest=True),
    )
    assert resumed_summary.completed_conversations == 2
    assert resumed_summary.failed_conversations == 0
    assert resumed_summary.metadata["resumed"] is True
    assert state["ingested"] == [("partial-ingest_c1", "s1"), ("partial-ingest_c2", "s2")]

    # 已完成的 ingest 与已进入 query 阶段的目录均禁止再 resume
    with pytest.raises(ConfigurationError, match="already completed ingest"):
        run_predictions(
            ds,
            provider,
            partial_ctx,
            policy=PredictionRunPolicy(skip_retrieval=True, resume_ingest=True),
        )

    query_summary = run_predictions(
        ds,
        provider,
        partial_ctx,
        policy=PredictionRunPolicy(skip_ingest=True),
        answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("A")),
    )
    assert query_summary.completed_questions == 2
    with pytest.raises(ConfigurationError, match="only supports incomplete 'ingest' runs"):
        run_predictions(
            ds,
            provider,
            partial_ctx,
            policy=PredictionRunPolicy(skip_retrieval=True, resume_ingest=True),
        )

    # 非 ingest 来源（run）同样不能通过 --resume 恢复
    full_run_ctx = RunContext.create("full-run-not-ingest", "membench", "http", "fake", tmp_path / "outputs")
    run_predictions(
        ds,
        provider,
        full_run_ctx,
        answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("A")),
    )
    with pytest.raises(ConfigurationError, match="only supports incomplete 'ingest' runs"):
        run_predictions(
            ds,
            provider,
            full_run_ctx,
            policy=PredictionRunPolicy(skip_retrieval=True, resume_ingest=True),
        )

    # CLI URL 变更告警检查（复用 smoke fixture 部分失败目录验证 stderr 告警）
    fail_ctx = RunContext.create("url-warn-ingest", "locomo", "http", "none", tmp_path / "outputs")
    smoke_ds = Dataset(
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
    manifest_only = ExperimentPaths.create(fail_ctx.run_dir)
    atomic_write_json(
        manifest_only.manifest_path,
        {
            "run_id": "url-warn-ingest",
            "run_mode": "ingest",
            "status": "failed",
            "benchmark_name": "locomo",
            "benchmark_variant": "locomo10",
            "streaming": False,
            "is_smoke": True,
            "dataset_was_truncated": False,
            "server_url": "http://127.0.0.1:8001",
            "memory_server": {"provider_method": "http", "declared_method": "mem0", "declared_version": "2.0.4-oss"},
            "stages": {"ingest": {"status": "failed"}},
        },
    )
    del smoke_ds
    capsys.readouterr()
    cli_main(["ingest", "--resume", "-b", "locomo", "--smoke", "-u", "http://127.0.0.1:8999", "--run-id", "url-warn-ingest", "--project-root", str(tmp_path)])
    assert "differs from prior ingest server_url" in capsys.readouterr().err
