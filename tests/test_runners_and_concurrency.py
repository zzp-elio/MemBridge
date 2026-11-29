"""执行流水线、流式交错、断点早期持久化、延迟区分与严格并发正确性测试。"""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import Any, Iterator

import pytest

from memory_benchmark.core import (
    ConfigurationError,
    Conversation,
    Dataset,
    GoldAnswerInfo,
    HttpMemoryProvider,
    IngestRequest,
    MemoryProvider,
    MetricResult,
    MockMemoryProvider,
    Question,
    Result,
    RetrievePayload,
    RetrieveRequest,
    Session,
    Turn,
    UnifiedCapability,
    create_provider,
)
from memory_benchmark.__main__ import _slice_dataset
from memory_benchmark.evaluators import create_evaluator
from memory_benchmark.readers import FakeAnswerLLMClient, FrameworkAnswerReader
from memory_benchmark.runners.evaluation import (
    calculate_score_statistics,
    run_artifact_evaluation,
)
from memory_benchmark.runners.prediction import PredictionRunPolicy, run_predictions
from memory_benchmark.storage import ExperimentPaths, RunContext, read_jsonl

pytestmark = pytest.mark.integration


def _simple_dataset() -> Dataset:
    return Dataset(
        dataset_name="locomo",
        conversations=[
            Conversation(
                conversation_id="conv-1",
                sessions=[
                    Session(
                        session_id="sess-1",
                        session_time="2026-05-01T10:00:00",
                        turns=[
                            Turn(turn_id="t1", speaker="Alice", content="I adopted a golden retriever named Mango."),
                            Turn(turn_id="t2", speaker="Bob", content="Mango is a lovely name!"),
                        ],
                    )
                ],
                questions=[
                    Question(
                        question_id="q1",
                        conversation_id="conv-1",
                        text="What is Alice's dog named?",
                        category="4",
                        capability=UnifiedCapability.FACT_RECALL,
                    )
                ],
                gold_answers={"q1": GoldAnswerInfo(question_id="q1", answer="Mango")},
            )
        ],
    )


def test_end_to_end_prediction_evaluation_and_latency_separation(tmp_path: Path) -> None:
    """串联 Ingest -> Retrieve -> Answer -> Eval，并严格区分客户端耗时与服务端 latency_ms。"""
    class SlowServerReport(MemoryProvider):
        method_name = "http"

        def ingest(self, request: IngestRequest) -> Result[None]:
            return Result.ok(None, latency_ms=10_000.0)

        def retrieve(self, request: RetrieveRequest) -> Result[RetrievePayload]:
            return Result.ok(RetrievePayload(formatted_memory="Mango"), latency_ms=10_000.0)

    reader = FrameworkAnswerReader(client=FakeAnswerLLMClient("Mango"))
    run_ctx = RunContext.create("e2e-run", "locomo", "http", "fake-answer", tmp_path / "outputs")
    pred_summary = run_predictions(
        _simple_dataset(),
        SlowServerReport(),
        run_ctx,
        answer_reader=reader,
        benchmark_variant="locomo10",
        manifest_extra={"answer_model": "answer-model", "judge_model": "judge-model"},
    )
    assert pred_summary.completed_questions == 1
    assert pred_summary.failed_conversations == 0
    assert pred_summary.efficiency_metrics["mean_server_retrieve_latency_ms"] == 10_000.0
    assert pred_summary.efficiency_metrics["mean_retrieve_latency_ms"] < 1_000.0
    assert pred_summary.efficiency_metrics["mean_retrieved_context_tokens"] > 0

    eval_summary = run_artifact_evaluation(run_ctx.run_dir, create_evaluator("f1"), expected_benchmark="locomo")
    assert eval_summary.mean_score == 1.0
    saved_summary = json.loads(Path(eval_summary.summary_path).read_text(encoding="utf-8"))
    assert "capability_breakdown" not in saved_summary
    assert saved_summary["category_breakdown"][0]["category"] == "4"
    score_records = read_jsonl(Path(eval_summary.score_path))
    assert score_records[0]["capability"] == UnifiedCapability.FACT_RECALL.value


def test_single_conversation_non_200_raises_error(tmp_path: Path) -> None:
    class FailingProvider(MemoryProvider):
        def ingest(self, request: IngestRequest) -> Result[None]:
            return Result.fail(code=504, message="Session ingest timed out")

        def retrieve(self, request: RetrieveRequest) -> Result[RetrievePayload]:
            return Result.ok(RetrievePayload(formatted_memory="unused"))

    run_ctx = RunContext.create("fail-run", "locomo", "http", "fake", tmp_path / "outputs")
    with pytest.raises(RuntimeError, match="code=504"):
        run_predictions(_simple_dataset(), FailingProvider(), run_ctx)


def test_missing_prediction_and_undecidable_denominator_integrity(tmp_path: Path) -> None:
    """缺失预测按 0 计入总均分；UNDECIDABLE 标为 provisional 且从可判均分分子分母排除。"""
    ds = Dataset(
        dataset_name="locomo",
        conversations=[
            Conversation(
                conversation_id="conv-1",
                sessions=[Session(session_id="s1", turns=[Turn("t1", "Alice", "Mango")])],
                questions=[
                    Question(question_id="q1", conversation_id="conv-1", text="Dog?", capability=UnifiedCapability.FACT_RECALL),
                    Question(question_id="q2", conversation_id="conv-1", text="Where?", capability=UnifiedCapability.FACT_RECALL),
                ],
                gold_answers={
                    "q1": GoldAnswerInfo("q1", "Mango"),
                    "q2": GoldAnswerInfo("q2", "Paris"),
                },
            )
        ],
    )
    run_ctx = RunContext.create("missing-test", "locomo", "mock", "fake", tmp_path / "outputs")
    run_predictions(ds, MockMemoryProvider(), run_ctx, answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("Mango")))
    paths = ExperimentPaths.create(run_ctx.run_dir)
    kept = [r for r in read_jsonl(paths.method_predictions_path) if r["question_id"] == "q1"]
    paths.method_predictions_path.write_text(json.dumps(kept[0]) + "\n", encoding="utf-8")

    summary = run_artifact_evaluation(run_ctx.run_dir, create_evaluator("f1"), expected_benchmark="locomo")
    assert summary.total_questions == 2
    assert summary.missing_questions == 1
    assert summary.completion_rate == 0.5
    assert summary.conditional_mean_score == 1.0
    assert summary.mean_score == 0.5

    class _Scripted:
        metric_name = "llm_judge"

        def evaluate(self, question, answer, gold):
            verdict = {"q1": "CORRECT", "q2": "UNDECIDABLE"}[question.question_id]
            return MetricResult(
                metric_name="llm_judge",
                score=1.0 if verdict == "CORRECT" else 0.0,
                is_correct=True if verdict == "CORRECT" else None,
                details={"verdict": verdict, "exclude_from_scorable_mean": verdict == "UNDECIDABLE"},
            )

    full_rows = [
        {"question_id": "q1", "conversation_id": "conv-1", "answer": "Mango", "metadata": {}},
        {"question_id": "q2", "conversation_id": "conv-1", "answer": "maybe", "metadata": {}},
    ]
    paths.method_predictions_path.write_text("".join(json.dumps(r) + "\n" for r in full_rows), encoding="utf-8")
    summary_u = run_artifact_evaluation(run_ctx.run_dir, _Scripted(), expected_benchmark="locomo")
    saved = json.loads(paths.metric_summary_path("llm_judge").read_text(encoding="utf-8"))
    assert summary_u.provisional is True
    assert summary_u.undecidable_count == 1
    assert summary_u.mean_score == 1.0
    assert "capability_breakdown" not in saved
    assert saved["scored_questions"] == 1
    assert saved["undecidable_count"] == 1
    score_rows = read_jsonl(paths.metric_scores_path("llm_judge"))
    assert all(row["capability"] == UnifiedCapability.FACT_RECALL.value for row in score_rows)
    stats = calculate_score_statistics(score_rows)
    assert stats["overall_score"] == summary_u.mean_score


def test_beam_event_ordering_alignment_error_propagates_to_summary_and_provisional(tmp_path: Path) -> None:
    """BEAM event_ordering 对齐失败不篡改 rubric 主分，但必须标 provisional 并暴露错误计数。"""
    beam_ds = Dataset(
        dataset_name="beam",
        conversations=[
            Conversation(
                conversation_id="bc1",
                sessions=[Session(session_id="s1", turns=[Turn("t1", "user", "First A then B")])],
                questions=[
                    Question(
                        question_id="b_eo",
                        conversation_id="bc1",
                        text="Order the events",
                        category="event_ordering",
                        capability=UnifiedCapability.TEMPORAL,
                    )
                ],
                gold_answers={
                    "b_eo": GoldAnswerInfo(
                        question_id="b_eo",
                        answer="A\nB",
                        metadata={"rubric": ["Includes A", "Includes B"]},
                    )
                },
            )
        ],
    )
    run_ctx = RunContext.create("beam-eo-err", "beam", "mock", "fake", tmp_path / "outputs")
    run_predictions(
        beam_ds,
        MockMemoryProvider(),
        run_ctx,
        answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("A\nB")),
    )
    ev = create_evaluator(
        "llm_judge",
        benchmark_name="beam",
        completion_fn=lambda **_: '{"score": 1.0, "reason": "ok"}',
        equivalence_fn=lambda **_: (_ for _ in ()).throw(RuntimeError("equiv backend timeout")),
    )
    eval_summary = run_artifact_evaluation(run_ctx.run_dir, ev, expected_benchmark="beam")
    assert eval_summary.mean_score == pytest.approx(1.0)
    assert eval_summary.judge_error_count == 0
    assert eval_summary.event_ordering_error_count == 1
    assert eval_summary.provisional is True
    saved_summary = json.loads(Path(eval_summary.summary_path).read_text(encoding="utf-8"))
    assert saved_summary["provisional"] is True
    assert saved_summary["event_ordering_error_count"] == 1
    assert saved_summary["event_ordering_metrics"]["error_count"] == 1


def test_static_run_matches_staged_ingest_query_eval_semantics(tmp_path: Path) -> None:
    provider_full = create_provider("mock", config={"context_by_query": {"What is Alice's dog named?": "Mango"}})
    ctx_full = RunContext.create("shared-key", "locomo", "mock", "fake", tmp_path / "full")
    run_predictions(
        _simple_dataset(),
        provider_full,
        ctx_full,
        answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("Mango")),
    )
    eval_full = run_artifact_evaluation(ctx_full.run_dir, create_evaluator("f1"))

    provider_staged = create_provider("mock", config={"context_by_query": {"What is Alice's dog named?": "Mango"}})
    ctx_staged = RunContext.create("shared-key", "locomo", "mock", "fake", tmp_path / "staged")
    run_predictions(_simple_dataset(), provider_staged, ctx_staged, policy=PredictionRunPolicy(skip_retrieval=True))
    run_predictions(
        _simple_dataset(),
        provider_staged,
        ctx_staged,
        policy=PredictionRunPolicy(skip_ingest=True),
        answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("Mango")),
    )
    eval_staged = run_artifact_evaluation(ctx_staged.run_dir, create_evaluator("f1"))

    assert eval_full.mean_score == eval_staged.mean_score == 1.0
    assert read_jsonl(ExperimentPaths.create(ctx_full.run_dir).answer_prompts_path)[0]["formatted_memory"] == (
        read_jsonl(ExperimentPaths.create(ctx_staged.run_dir).answer_prompts_path)[0]["formatted_memory"]
    )


def test_streaming_interleaved_chronology_and_staged_rejection(tmp_path: Path) -> None:
    """带有 after_session_id 的流式评测严格按 ingest->retrieve->下一 ingest 交错，绝不泄题，且禁止拆段。"""
    seen_at_query: dict[str, list[str]] = {}
    trace: list[tuple[str, str]] = []

    class InterleavedTracker(MemoryProvider):
        def __init__(self) -> None:
            self.turns: list[str] = []

        def ingest(self, request: IngestRequest) -> Result[None]:
            trace.append(("ingest", request.session.session_id))
            self.turns.extend(t.content for t in request.session.turns)
            return Result.ok(latency_ms=5.0)

        def retrieve(self, request: RetrieveRequest) -> Result[RetrievePayload]:
            trace.append(("retrieve", request.query))
            seen_at_query[request.query] = list(self.turns)
            return Result.ok(RetrievePayload(formatted_memory="; ".join(self.turns)), latency_ms=2.0)

    streaming_ds = Dataset(
        dataset_name="halumem",
        conversations=[
            Conversation(
                conversation_id="hc1",
                sessions=[
                    Session(session_id="s1", turns=[Turn("t1", "user", "Works in Beijing.")]),
                    Session(session_id="s2", turns=[Turn("t2", "user", "Moved to Shanghai.")]),
                ],
                questions=[
                    Question(question_id="q1", conversation_id="hc1", text="Where in s1?", after_session_id="s1"),
                    Question(question_id="q2", conversation_id="hc1", text="Where in s2?", after_session_id="s2"),
                ],
                gold_answers={
                    "q1": GoldAnswerInfo("q1", "Beijing"),
                    "q2": GoldAnswerInfo("q2", "Shanghai"),
                },
            )
        ],
        metadata={"streaming": True},
    )

    run_ctx = RunContext.create("stream-order", "halumem", "http", "fake", tmp_path / "outputs")
    run_predictions(
        streaming_ds,
        InterleavedTracker(),
        run_ctx,
        answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("Beijing")),
    )
    assert trace == [
        ("ingest", "s1"),
        ("retrieve", "Where in s1?"),
        ("ingest", "s2"),
        ("retrieve", "Where in s2?"),
    ]
    assert seen_at_query["Where in s1?"] == ["Works in Beijing."]
    assert seen_at_query["Where in s2?"] == ["Works in Beijing.", "Moved to Shanghai."]

    with pytest.raises(ConfigurationError, match="(?i)streaming"):
        run_predictions(
            streaming_ds,
            InterleavedTracker(),
            RunContext.create("illegal-staged", "halumem", "http", "fake", tmp_path / "outputs"),
            policy=PredictionRunPolicy(skip_ingest=True),
        )

    # max_sessions 截断时自动过滤绑定到被删 session 的流式问题，避免无效引用
    sliced = _slice_dataset(streaming_ds, max_sessions=1)
    assert [q.question_id for q in sliced.conversations[0].questions] == ["q1"]


@contextmanager
def _instrumented_memory_http_server(
    *,
    barrier_workers: int = 0,
    flaky_retry_key_substr: str | None = None,
    fail_key_and_session: tuple[str, str] | None = None,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """带同步原语、并发在途计数器、按隔离空间追踪与故障注入的本地 HTTP Memory Server。"""
    lock = threading.Lock()
    barrier = threading.Barrier(barrier_workers) if barrier_workers >= 2 else None
    state: dict[str, Any] = {
        "in_flight": 0,
        "max_in_flight": 0,
        "barrier_arrivals": 0,
        "traces": {},
        "memories": {},
        "seen_sessions": set(),
        "flaky_attempts": 0,
    }

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            iso_key = str(body["isolation_key"])

            entered_barrier = False
            with lock:
                state["in_flight"] += 1
                if state["in_flight"] > state["max_in_flight"]:
                    state["max_in_flight"] = state["in_flight"]
                if self.path == "/ingest":
                    sess = body["session"]
                    sid = str(sess["session_id"])
                    if barrier is not None and sid.endswith("s1") and state["barrier_arrivals"] < barrier_workers:
                        state["barrier_arrivals"] += 1
                        entered_barrier = True

            try:
                if entered_barrier and barrier is not None:
                    barrier.wait(timeout=5.0)

                if self.path == "/ingest":
                    sess = body["session"]
                    sid = str(sess["session_id"])

                    with lock:
                        if flaky_retry_key_substr and flaky_retry_key_substr in iso_key and sid.endswith("s1"):
                            state["flaky_attempts"] += 1
                            if state["flaky_attempts"] == 1:
                                self._send_json(503, {"code": 503, "message": "transient overload"})
                                return
                        if fail_key_and_session and fail_key_and_session[0] in iso_key and sid == fail_key_and_session[1]:
                            state["traces"].setdefault(iso_key, []).append(("ingest_failed", sid))
                            self._send_json(500, {"code": 500, "message": "injected failure"})
                            return

                        state["traces"].setdefault(iso_key, []).append(("ingest", sid))
                        dedup_key = (iso_key, sid)
                        if dedup_key not in state["seen_sessions"]:
                            state["seen_sessions"].add(dedup_key)
                            bucket = state["memories"].setdefault(iso_key, [])
                            for t in sess["turns"]:
                                bucket.append(f"{t['speaker']}: {t['content']}")
                        self._send_json(200, {"code": 200, "message": "ok", "data": None, "latency_ms": 1.0})
                        return

                if self.path == "/retrieve":
                    query = str(body["query"])
                    with lock:
                        state["traces"].setdefault(iso_key, []).append(("retrieve", query))
                        formatted = "\n".join(state["memories"].get(iso_key, []))
                    self._send_json(
                        200,
                        {"code": 200, "message": "ok", "data": {"formatted_memory": formatted}, "latency_ms": 1.0},
                    )
                    return

                self._send_json(404, {"code": 404, "message": "not found"})
            finally:
                with lock:
                    state["in_flight"] -= 1

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("workers", [2, 3])
def test_concurrent_static_conversations_barrier_overlap_limit_isolation_and_order(
    tmp_path: Path,
    workers: int,
) -> None:
    """用 Barrier + 计数器真实证实静态并发重叠、worker 上限、同 key 顺序、跨 key 隔离与确定性产物。"""
    convs = [
        Conversation(
            conversation_id=f"c{i}",
            sessions=[
                Session(session_id="s1", turns=[Turn(f"t{i}1", "Alice", f"SecretToken-{i}-S1")]),
                Session(session_id="s2", turns=[Turn(f"t{i}2", "Bob", f"SecretToken-{i}-S2")]),
            ],
            questions=[Question(question_id=f"q{i}", conversation_id=f"c{i}", text=f"Fact {i}?")],
            gold_answers={f"q{i}": GoldAnswerInfo(f"q{i}", f"SecretToken-{i}")},
        )
        for i in range(3)
    ]
    ds = Dataset(dataset_name="locomo", conversations=convs)

    with _instrumented_memory_http_server(barrier_workers=workers) as (url, state):
        provider = HttpMemoryProvider(base_url=url, timeout_seconds=10.0)
        run_ctx = RunContext.create(f"conc-w{workers}", "locomo", "http", "fake", tmp_path / "outputs")
        summary = run_predictions(
            ds,
            provider,
            run_ctx,
            policy=PredictionRunPolicy(max_workers=workers),
            answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("ok")),
        )

    assert summary.total_conversations == 3
    assert summary.completed_conversations == 3
    assert summary.failed_conversations == 0
    assert state["max_in_flight"] == workers

    for i in range(3):
        iso_key = f"conc-w{workers}_c{i}"
        assert state["traces"][iso_key] == [
            ("ingest", "s1"),
            ("ingest", "s2"),
            ("retrieve", f"Fact {i}?"),
        ]

    paths = ExperimentPaths.create(run_ctx.run_dir)
    prompts = read_jsonl(paths.answer_prompts_path)
    assert [p["conversation_id"] for p in prompts] == ["c0", "c1", "c2"]
    for i, rec in enumerate(prompts):
        mem = rec["formatted_memory"]
        assert f"SecretToken-{i}-S1" in mem and f"SecretToken-{i}-S2" in mem
        for other in range(3):
            if other != i:
                assert f"SecretToken-{other}" not in mem


def test_concurrent_streaming_interleaved_retry_and_failure_isolation(tmp_path: Path) -> None:
    """并发 HaluMem 流式评测：验证 Barrier 重叠、503 幂等重试不重复写入、单对话失败不阻断其他对话。"""
    convs = [
        Conversation(
            conversation_id=f"h{i}",
            sessions=[
                Session(session_id="s1", turns=[Turn(f"t{i}1", "user", f"HaluFact-{i}-One")]),
                Session(session_id="s2", turns=[Turn(f"t{i}2", "user", f"HaluFact-{i}-Two")]),
            ],
            questions=[
                Question(question_id=f"hq{i}_1", conversation_id=f"h{i}", text=f"Ask1-{i}?", after_session_id="s1"),
                Question(question_id=f"hq{i}_2", conversation_id=f"h{i}", text=f"Ask2-{i}?", after_session_id="s2"),
            ],
            gold_answers={
                f"hq{i}_1": GoldAnswerInfo(f"hq{i}_1", f"HaluFact-{i}-One"),
                f"hq{i}_2": GoldAnswerInfo(f"hq{i}_2", f"HaluFact-{i}-Two"),
            },
        )
        for i in range(3)
    ]
    ds = Dataset(dataset_name="halumem", conversations=convs, metadata={"streaming": True})

    with _instrumented_memory_http_server(
        barrier_workers=2,
        flaky_retry_key_substr="_h0",
        fail_key_and_session=("_h1", "s2"),
    ) as (url, state):
        provider = HttpMemoryProvider(base_url=url, timeout_seconds=10.0, max_retries=2)
        run_ctx = RunContext.create("halu-conc", "halumem", "http", "fake", tmp_path / "outputs")
        summary = run_predictions(
            ds,
            provider,
            run_ctx,
            policy=PredictionRunPolicy(max_workers=2),
            answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("ok")),
        )

    assert state["max_in_flight"] >= 2
    assert state["max_in_flight"] <= 2
    assert state["flaky_attempts"] >= 2
    assert summary.total_conversations == 3
    assert summary.completed_conversations == 2
    assert summary.failed_conversations == 1
    assert summary.completed_questions == 4

    for ok_id in ("h0", "h2"):
        idx = int(ok_id[1:])
        assert state["traces"][f"halu-conc_{ok_id}"] == [
            ("ingest", "s1"),
            ("retrieve", f"Ask1-{idx}?"),
            ("ingest", "s2"),
            ("retrieve", f"Ask2-{idx}?"),
        ]
        # 幂等去重：h0 在 503 重试后 s1 只存储一次
        s1_turns = [entry for entry in state["memories"][f"halu-conc_{ok_id}"] if "One" in entry]
        assert len(s1_turns) == 1

    paths = ExperimentPaths.create(run_ctx.run_dir)
    prompts = read_jsonl(paths.answer_prompts_path)
    assert [p["question_id"] for p in prompts] == ["hq0_1", "hq0_2", "hq2_1", "hq2_2"]
    by_q = {p["question_id"]: p["formatted_memory"] for p in prompts}
    assert "HaluFact-0-One" in by_q["hq0_1"] and "HaluFact-0-Two" not in by_q["hq0_1"]
    assert "HaluFact-0-Two" in by_q["hq0_2"]

    statuses = json.loads(paths.conversation_status_path.read_text(encoding="utf-8"))
    assert statuses["h0"]["status"] == "completed"
    assert statuses["h1"]["status"] == "failed"
    assert statuses["h2"]["status"] == "completed"
