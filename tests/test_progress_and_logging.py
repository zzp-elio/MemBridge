"""终端 Rich 实时进度、非 TTY 降级、RunLogger 脱敏及 HTTP/Judge 重试可观测性测试。"""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import threading
from typing import Any, Iterator

import pytest
from rich.console import Console

from memory_benchmark.__main__ import main as cli_main
from memory_benchmark.benchmark_adapters import get_adapter, smoke_fixtures_root
from memory_benchmark.core import (
    Conversation,
    Dataset,
    GoldAnswerInfo,
    HttpMemoryProvider,
    IngestRequest,
    MemoryProvider,
    Question,
    Result,
    RetrievePayload,
    RetrieveRequest,
    Session,
    Turn,
    UnifiedCapability,
)
from memory_benchmark.evaluators import create_evaluator
from memory_benchmark.readers import FakeAnswerLLMClient, FrameworkAnswerReader
from memory_benchmark.runners.evaluation import run_artifact_evaluation
from memory_benchmark.runners.prediction import (
    PredictionRunPolicy,
    run_offline_answer,
    run_predictions,
)
from memory_benchmark.storage import ExperimentPaths, RunContext, read_jsonl
from memory_benchmark.utils.run_logger import (
    ExperimentProgress,
    RunLogger,
    redact_url,
    sanitize_log_text,
    sanitize_payload,
)

pytestmark = pytest.mark.integration


def test_sanitization_and_markup_safety(tmp_path: Path) -> None:
    """敏感凭据、认证头、记忆/答案正文被剥离，Rich 方括号文本不触发解析异常。"""
    assert redact_url("https://alice:topsecret@api.example.com:8443/v1/chat?api_key=123#frag") == (
        "https://api.example.com:8443/v1/chat"
    )
    safe = sanitize_log_text(
        "Bearer abc.def.ghi sk-supersecret123456 https://u:pw@host:9000/ingest?token=1 api_key=rawval"
    )
    assert "topsecret" not in safe and "pw" not in safe
    assert "abc.def.ghi" not in safe and "sk-supersecret123456" not in safe and "rawval" not in safe
    assert "token=1" not in safe

    cleaned_payload = sanitize_payload(
        {
            "api_key": "sk-secret123456",
            "authorization": "Bearer secret-tok",
            "formatted_memory": "PRIVATE MEMORY TEXT",
            "answer_prompt": "PRIVATE PROMPT TEXT",
            "answer": "PRIVATE ANSWER",
            "server_url": "https://user:pass@127.0.0.1:8002/ingest?debug=1",
            "context_tokens": 42,
            "error": "[red]bad [0] sk-innersecret999[/red]",
        }
    )
    assert cleaned_payload["api_key"] == "<redacted>"
    assert cleaned_payload["authorization"] == "<redacted>"
    assert cleaned_payload["formatted_memory"] == "<redacted>"
    assert cleaned_payload["answer_prompt"] == "<redacted>"
    assert cleaned_payload["answer"] == "<redacted>"
    assert cleaned_payload["server_url"] == "https://127.0.0.1:8002/ingest"
    assert cleaned_payload["context_tokens"] == 42
    assert "sk-innersecret999" not in cleaned_payload["error"]

    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, no_color=True, highlight=False)
    logger = RunLogger(tmp_path / "logs", console=console, is_tty=False)
    logger.warning("Bracketed [invalid][bold red] message with sk-1234567890abcdef", to_console=True)
    logger.debug("debug detail line")
    logger.log_event("test_evt", {"formatted_memory": "should not leak", "turns": ["secret"]})

    run_log_text = logger.run_log_path.read_text(encoding="utf-8")
    assert "[WARNING]" in run_log_text
    assert "[DEBUG] debug detail line" in run_log_text
    assert "sk-1234567890abcdef" not in run_log_text
    assert "sk-1234567890abcdef" not in buf.getvalue()
    assert "[invalid][bold red]" in buf.getvalue()

    events = read_jsonl(logger.events_path)
    assert len(events) == 1
    assert events[0]["payload"]["formatted_memory"] == "<redacted>"
    assert events[0]["payload"]["turns"] == "<redacted>"


def test_redaction_handles_malformed_urls_and_quoted_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("API_KEY", "opaque-example-credential")
    monkeypatch.setenv("MEMORY_SERVER_TOKEN", "custom-memory-token")
    for url in (
        "https://user:private@host:bad/ingest",
        "https://user:private@host:99999/ingest",
        "https://[broken",
    ):
        assert redact_url(url) == "<invalid-url>"
        assert sanitize_payload({"server_url": url})["server_url"] == "<invalid-url>"
        assert "<invalid-url>" in sanitize_log_text(url)

    message = (
        'HTTP 401 {"api_key": "quoted-key with spaces", '
        "'password': 'quoted-pass', "
        '"Authorization": "Basic dXNlcjpwYXNz"} '
        "opaque-example-credential custom-memory-token "
        "https://user:private@host:bad/ingest"
    )
    buf = io.StringIO()
    logger = RunLogger(
        tmp_path / "logs",
        console=Console(file=buf, force_terminal=False, no_color=True),
        is_tty=False,
    )
    logger.warning(message)
    logger.log_event("remote_error", {"error": message})
    for output in (
        buf.getvalue(),
        logger.run_log_path.read_text(encoding="utf-8"),
        logger.events_path.read_text(encoding="utf-8"),
    ):
        assert "HTTP 401" in output
        for secret in (
            "quoted-key", "with spaces", "quoted-pass", "dXNlcjpwYXNz",
            "opaque-example-credential", "custom-memory-token", "user:private",
        ):
            assert secret not in output


def test_live_progress_updates_during_execution_and_tracks_active_workers(tmp_path: Path) -> None:
    """通过 Gate/Barrier 验证长耗时期间实时递增更新（非仅结束绘制）与实际活跃 worker 计数。"""
    ds = Dataset(
        dataset_name="locomo",
        conversations=[
            Conversation(
                conversation_id=f"c{i}",
                sessions=[
                    Session(session_id="s1", turns=[Turn(f"t{i}1", "Alice", f"Fact {i}-1")]),
                    Session(session_id="s2", turns=[Turn(f"t{i}2", "Alice", f"Fact {i}-2")]),
                ],
                questions=[Question(question_id=f"q{i}", conversation_id=f"c{i}", text=f"Q{i}?")],
                gold_answers={f"q{i}": GoldAnswerInfo(f"q{i}", "ok")},
            )
            for i in range(2)
        ],
    )

    s1_done = threading.Barrier(2)
    release_s2 = threading.Event()
    observed_during_run: dict[str, str] = {}

    class _GatedProvider(MemoryProvider):
        def ingest(self, request: IngestRequest) -> Result[None]:
            if request.session_id == "s1":
                s1_done.wait(timeout=5.0)
                return Result.ok(None, latency_ms=1.0)
            assert release_s2.wait(timeout=5.0)
            return Result.ok(None, latency_ms=1.0)

        def retrieve(self, request: RetrieveRequest) -> Result[RetrievePayload]:
            return Result.ok(RetrievePayload(formatted_memory="ctx"), latency_ms=1.0)

    # 1. 非 TTY 模式在 s2 尚未放行时就应能从 stderr 看到 2/4 (50.0%) 与 active workers=2/2
    plain_buf = io.StringIO()
    plain_console = Console(file=plain_buf, force_terminal=False, no_color=True, highlight=False, width=140)
    run_ctx = RunContext.create("live-plain", "locomo", "mock", "fake", tmp_path / "outputs")

    def _observer() -> None:
        deadline = threading.Event()
        for _ in range(100):
            text = plain_buf.getvalue()
            if "2/4" in text and "workers=2/2" in text:
                observed_during_run["plain"] = text
                break
            deadline.wait(0.02)
        release_s2.set()

    with ExperimentProgress(console=plain_console, is_tty=False, plain_interval_seconds=0.05) as progress:
        obs = threading.Thread(target=_observer, daemon=True)
        obs.start()
        summary = run_predictions(
            ds,
            _GatedProvider(),
            run_ctx,
            policy=PredictionRunPolicy(max_workers=2),
            answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("ok")),
            progress=progress,
        )
        obs.join(timeout=5.0)

    assert summary.completed_conversations == 2
    assert "plain" in observed_during_run
    assert "\x1b[" not in plain_buf.getvalue()
    assert "\r" not in plain_buf.getvalue()

    # 2. TTY 模式下启用 Rich 动态 Live 并确保可靠停止
    tty_buf = io.StringIO()
    tty_console = Console(file=tty_buf, force_terminal=True, no_color=False, width=140)
    run_ctx_tty = RunContext.create("live-tty", "locomo", "mock", "fake", tmp_path / "outputs")
    with ExperimentProgress(console=tty_console, is_tty=True) as tty_progress:
        res_tty = run_predictions(
            ds,
            HttpMemoryProvider(
                "http://127.0.0.1:1",
                transport=lambda u, p, t: {
                    "code": 200,
                    "message": "ok",
                    "data": None if u.endswith("/ingest") else {"formatted_memory": "ctx"},
                    "latency_ms": 1.0,
                },
            ),
            run_ctx_tty,
            policy=PredictionRunPolicy(max_workers=1),
            answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("ok")),
            progress=tty_progress,
        )
    assert res_tty.completed_conversations == 2
    assert tty_progress._started is False
    assert "Ingest" in tty_buf.getvalue() and "Retrieve & Answer" in tty_buf.getvalue()


@contextmanager
def _flaky_and_partial_server() -> Iterator[tuple[str, dict[str, Any]]]:
    lock = threading.Lock()
    state: dict[str, Any] = {"attempts": {}, "traces": {}, "seen_resume": set()}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8"))
            iso_key = str(body["isolation_key"])
            if self.path == "/ingest":
                sid = str(body["session"]["session_id"])
                with lock:
                    state["traces"].setdefault(iso_key, []).append(("ingest", sid))
                    key = (iso_key, sid)
                    count = state["attempts"].get(key, 0) + 1
                    state["attempts"][key] = count
                    already_stored = key in state["seen_resume"]
                if "_h0" in iso_key and sid == "s1" and count == 1:
                    self._send(503, {"code": 503, "message": "busy right now"})
                    return
                if "_h1" in iso_key and sid == "s2":
                    self._send(500, {"code": 500, "message": "simulated s2 crash"})
                    return
                if "resume_smoke" in iso_key and sid == "session_2" and count == 1:
                    self._send(500, {"code": 500, "message": "transient batch crash"})
                    return
                if already_stored:
                    self._send(200, {"code": 200, "message": "already processed", "data": None, "latency_ms": 1.0})
                    return
                with lock:
                    state["seen_resume"].add(key)
                self._send(200, {"code": 200, "message": "ok", "data": None, "latency_ms": 1.0})
                return
            if self.path == "/retrieve":
                with lock:
                    state["traces"].setdefault(iso_key, []).append(("retrieve", str(body["query"])))
                self._send(200, {"code": 200, "message": "ok", "data": {"formatted_memory": "HaluFact"}, "latency_ms": 1.0})
                return
            self._send(404, {"code": 404, "message": "not found"})

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()


def test_http_retry_single_failure_logging_and_streaming_interleaved_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 HTTP 503 重试事件、流式交错并发进度、部分失败不重复写 conversation_failed 且不补齐 100%。"""
    monkeypatch.setattr("memory_benchmark.core.provider_protocol.time.sleep", lambda *_: None)
    ds = Dataset(
        dataset_name="halumem",
        metadata={"streaming": True},
        conversations=[
            Conversation(
                conversation_id=cid,
                sessions=[
                    Session(session_id="s1", turns=[Turn(f"{cid}t1", "user", "First")]),
                    Session(session_id="s2", turns=[Turn(f"{cid}t2", "user", "Second")]),
                ],
                questions=[
                    Question(question_id=f"{cid}q1", conversation_id=cid, text="Q1?", after_session_id="s1"),
                    Question(question_id=f"{cid}q2", conversation_id=cid, text="Q2?", after_session_id="s2"),
                ],
                gold_answers={
                    f"{cid}q1": GoldAnswerInfo(f"{cid}q1", "HaluFact"),
                    f"{cid}q2": GoldAnswerInfo(f"{cid}q2", "HaluFact"),
                },
            )
            for cid in ("h0", "h1")
        ],
    )

    err_buf = io.StringIO()
    err_console = Console(file=err_buf, force_terminal=False, no_color=True, highlight=False, width=140)
    with _flaky_and_partial_server() as (url, state):
        provider = HttpMemoryProvider(base_url=url, max_retries=2)
        run_ctx = RunContext.create("halu-prog", "halumem", "http", "fake", tmp_path / "outputs")
        with ExperimentProgress(console=err_console, is_tty=False) as progress:
            summary = run_predictions(
                ds,
                provider,
                run_ctx,
                policy=PredictionRunPolicy(max_workers=2),
                answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("HaluFact")),
                progress=progress,
            )

    assert summary.completed_conversations == 1
    assert summary.failed_conversations == 1
    assert state["traces"]["halu-prog_h0"] == [
        ("ingest", "s1"),
        ("ingest", "s1"),  # 503 retry
        ("retrieve", "Q1?"),
        ("ingest", "s2"),
        ("retrieve", "Q2?"),
    ]

    stderr_text = err_buf.getvalue()
    assert "Ingest (streaming): 3/4 (75.0%) | completed_with_failures | remaining=1 fail_convs=1" in stderr_text
    assert "Retrieve & Answer (interleaved): 3/4 (75.0%) | completed_with_failures | remaining=1 fail_convs=1" in stderr_text
    assert "HTTP retry /ingest attempt 1/2" in stderr_text

    paths = ExperimentPaths.create(run_ctx.run_dir)
    events = read_jsonl(paths.logs_dir / "events.jsonl")
    retries = [e for e in events if e["event"] == "http_retry"]
    assert len(retries) == 1
    assert retries[0]["payload"]["endpoint"] == "/ingest"
    assert retries[0]["payload"]["attempt"] == 1
    assert retries[0]["payload"]["max_attempts"] == 2
    assert "503" in retries[0]["payload"]["reason"]

    conv_failures = [e for e in events if e["event"] == "conversation_failed"]
    assert len(conv_failures) == 1
    assert conv_failures[0]["payload"]["conversation_id"] == "h1"

    session_failures = [e for e in events if e["event"] == "session_failed"]
    assert len(session_failures) == 1
    assert session_failures[0]["payload"]["session_id"] == "s2"


def test_staged_commands_beam_eval_and_interrupt_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验证 ingest/resume/query/answer/eval 分阶段进度、BEAM 按题计进度、stdout 纯 JSON 与中断退出清理。"""
    with _flaky_and_partial_server() as (url, _):
        # 1. ingest -> --resume -> query -> answer -> eval (全部验证纯 JSON stdout 且阶段各自准确)
        assert cli_main(["ingest", "--smoke", "-b", "locomo", "-u", url, "--server-method", "mem0", "--server-version", "v1", "--run-id", "dup_stage", "--project-root", str(tmp_path)]) == 0
        out1 = json.loads(capsys.readouterr().out)
        assert out1["ingest_summary"]["completed_conversations"] == 2

        assert cli_main(["query", "--smoke", "-b", "locomo", "-u", url, "--mock-llm", "--run-id", "dup_stage", "--project-root", str(tmp_path)]) == 0
        out2 = json.loads(capsys.readouterr().out)
        assert out2["prediction"]["completed_questions"] == 2

        assert cli_main(["answer", "--run-dir", str(tmp_path / "outputs" / "dup_stage"), "--mock-llm", "-w", "2"]) == 0
        out3 = json.loads(capsys.readouterr().out)
        assert out3["offline_answer"]["completed_questions"] == 2

        assert cli_main(["eval", "--run-dir", str(tmp_path / "outputs" / "dup_stage"), "--metrics", "f1,exact_match"]) == 0
        eval_cap = capsys.readouterr()
        out4 = json.loads(eval_cap.out)
        assert len(out4["evaluations"]) == 2
        assert "Eval (f1): 2/2" in eval_cap.err
        assert "Eval (exact_match): 2/2" in eval_cap.err
        assert "Evaluated " not in eval_cap.out

        # 1b. ingest 部分失败后显式 --resume：仅显示 Ingest (resume)，且对幂等响应标记 skips=2 并完成 3/3
        assert cli_main(["ingest", "--smoke", "-b", "locomo", "-u", url, "--server-method", "mem0", "--server-version", "v1", "--run-id", "resume_smoke", "--project-root", str(tmp_path)]) == 1
        capsys.readouterr()
        assert cli_main(["ingest", "--resume", "--smoke", "-b", "locomo", "-u", url, "--run-id", "resume_smoke", "--project-root", str(tmp_path)]) == 0
        res_cap = capsys.readouterr()
        out_res = json.loads(res_cap.out)
        assert out_res["ingest_summary"]["resumed"] is True
        assert "Ingest (resume): 3/3 (100.0%)" in res_cap.err
        assert "skips=2" in res_cap.err
        assert "Retrieve & Answer" not in res_cap.err

    # 2. BEAM smoke (2 题, 4 条 rubric): Eval(llm_judge) 总数应为 2 题而非 4 条 rubric，且单题报错时不补齐 100%
    beam_ds = get_adapter("beam", smoke_fixtures_root(), variant="100k").load()
    beam_ctx = RunContext.create("beam-eval-prog", "beam", "mock", "fake", tmp_path / "outputs")
    run_predictions(
        beam_ds,
        HttpMemoryProvider("http://127.0.0.1:1", transport=lambda u, p, t: {"code": 200, "message": "ok", "data": None if u.endswith("/ingest") else {"formatted_memory": "ctx"}, "latency_ms": 1.0}),
        beam_ctx,
        answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("Item 1\nItem 2")),
    )
    capsys.readouterr()

    eval_buf = io.StringIO()
    eval_console = Console(file=eval_buf, force_terminal=False, no_color=True, highlight=False, width=140)
    call_idx = {"n": 0}

    def _partial_fail_judge(*, system_prompt: str, user_prompt: str) -> str:
        call_idx["n"] += 1
        if call_idx["n"] <= 2:
            return '{"reason": "ok", "verdict": "CORRECT"}'
        return "garbled unparseable payload"

    with ExperimentProgress(console=eval_console, is_tty=False) as eval_prog:
        beam_summary = run_artifact_evaluation(
            beam_ctx.run_dir,
            create_evaluator(
                "llm_judge",
                benchmark_name="beam",
                completion_fn=_partial_fail_judge,
                equivalence_fn=lambda **_: "NO",
            ),
            expected_benchmark="beam",
            progress=eval_prog,
        )
    assert beam_summary.total_questions == 2
    assert "beam · Eval (llm_judge): 1/2 (50.0%) | completed_with_errors | err=1" in eval_buf.getvalue()

    # 3. 模拟运行中 KeyboardInterrupt：Live 安全停止，manifest 标记 interrupted，CLI 返回 130 且 stdout 为空
    tty_buf = io.StringIO()
    tty_console = Console(file=tty_buf, force_terminal=True, width=120)
    shared_prog = ExperimentProgress(console=tty_console, is_tty=True)
    with pytest.raises(KeyboardInterrupt):
        with shared_prog:
            shared_prog.begin_stage("locomo · Ingest", total=2)
            raise KeyboardInterrupt
    assert shared_prog._started is False

    def _interrupting_ingest(request: IngestRequest) -> Result[None]:
        raise KeyboardInterrupt

    monkeypatch.setattr("memory_benchmark.__main__._build_provider", lambda _args: type("_IntProv", (), {"method_name": "mock", "ingest": staticmethod(_interrupting_ingest)})())
    capsys.readouterr()
    rc_int = cli_main(["ingest", "--smoke", "-b", "locomo", "-m", "mock", "--run-id", "int_run", "--project-root", str(tmp_path)])
    int_cap = capsys.readouterr()
    assert rc_int == 130
    assert int_cap.out == ""
    assert "Aborted by user." in int_cap.err
    int_manifest = json.loads((tmp_path / "outputs" / "int_run" / "manifest.json").read_text(encoding="utf-8"))
    assert int_manifest["status"] == "interrupted"

    # 4. 覆盖 run_offline_answer 带 progress 的标准日志闭环
    offline_log_events = read_jsonl(tmp_path / "outputs" / "dup_stage" / "logs" / "events.jsonl")
    assert any(e["event"] == "offline_answer_completed" for e in offline_log_events)
    assert any(e["event"] == "eval_completed" for e in offline_log_events)

    # 5. 验证 Judge 重试事件记录与 run -b all 单基准失败时 Suite 进度不补齐 5/5
    monkeypatch.setattr("memory_benchmark.evaluators.llm_judge.time.sleep", lambda *_: None)
    ev_ctx = RunContext.create("judge-retry-run", "locomo", "mock", "fake", tmp_path / "outputs")
    locomo_ds = get_adapter("locomo", smoke_fixtures_root()).load()
    run_predictions(
        locomo_ds,
        HttpMemoryProvider("http://127.0.0.1:1", transport=lambda u, p, t: {"code": 200, "message": "ok", "data": None if u.endswith("/ingest") else {"formatted_memory": "Louvre"}, "latency_ms": 1.0}),
        ev_ctx,
        answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("Louvre Museum")),
    )
    capsys.readouterr()

    class _FlakyCompletions:
        def __init__(self) -> None:
            self.calls = 0

        def create(self, **kwargs: Any) -> Any:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("rate limited sk-hidden-secret-key")
            msg = type("_Msg", (), {"content": '{"reason": "ok", "verdict": "CORRECT"}'})()
            choice = type("_Choice", (), {"message": msg})()
            return type("_Resp", (), {"choices": [choice]})()

    judge_eval = create_evaluator("llm_judge", benchmark_name="locomo")
    judge_eval._client = type("_Client", (), {"chat": type("_Chat", (), {"completions": _FlakyCompletions()})()})()
    eval_summary = run_artifact_evaluation(ev_ctx.run_dir, judge_eval, expected_benchmark="locomo")
    assert eval_summary.judge_error_count == 0
    retry_events = read_jsonl(ev_ctx.run_dir / "logs" / "events.jsonl")
    assert any(
        e["event"] == "judge_retry" and "sk-hidden-secret-key" not in e["payload"]["reason"]
        for e in retry_events
    )
    capsys.readouterr()

    # run -b all 模拟第二个基准 (longmemeval) 返回非零退出（部分失败），验证 Suite 不虚假显示 5/5
    class _SuiteMixProvider(MemoryProvider):
        method_name = "mock"

        def ingest(self, request: IngestRequest) -> Result[None]:
            if "_lme_smoke_update" in request.isolation_key:
                return Result.fail(code=500, message="lme conv failure")
            return Result.ok(None, latency_ms=1.0)

        def retrieve(self, request: RetrieveRequest) -> Result[RetrievePayload]:
            return Result.ok(RetrievePayload(formatted_memory="B"), latency_ms=1.0)

    monkeypatch.setattr("memory_benchmark.__main__._build_provider", lambda _args: _SuiteMixProvider())
    monkeypatch.setenv("API_KEY", "sk-suite-local")
    # Inject a deterministic OpenAI Stub for all Answer & Judge calls in suite
    monkeypatch.setattr(
        "memory_benchmark.readers.answer.FrameworkAnswerReader.generate_answer",
        lambda self, *, question, retrieval: type("_Ans", (), {
            "question_id": question.question_id,
            "conversation_id": question.conversation_id,
            "answer": "B",
            "metadata": {"answer_reader": "framework", "answer_model": "stub"},
        })(),
    )
    monkeypatch.setattr(
        "memory_benchmark.evaluators.llm_judge.LLMJudgeEvaluator._call_judge_llm",
        lambda self, system_prompt, user_prompt, *, json_mode=True: "NO" if not json_mode else '{"reason": "ok", "verdict": "WRONG"}',
    )
    rc_suite = cli_main(["run", "-b", "all", "--smoke", "-m", "mock", "--run-id", "suite_part_fail", "--project-root", str(tmp_path)])
    suite_cap = capsys.readouterr()
    assert rc_suite == 1
    assert "MemBridge Suite: 4/5 (80.0%) | completed_with_failures | fail=1" in suite_cap.err
    assert json.loads(suite_cap.out)["fusion_report"]["formal_eligible"] is False
