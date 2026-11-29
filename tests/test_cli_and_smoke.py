"""CLI 子命令、全五基准固定 Smoke 测试（本地 HTTP 服务 + 本地 Fake OpenAI Stub）与文档防漂移测试。"""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import threading
from typing import Any, Iterator

import pytest

from memory_benchmark.__main__ import _build_parser, _prepare_run_directory, generate_run_id, main as cli_main
from memory_benchmark.core import (
    ConfigurationError,
    Conversation,
    Dataset,
    GoldAnswerInfo,
    MockMemoryProvider,
    Question,
    Session,
    Turn,
)
from memory_benchmark.readers import FakeAnswerLLMClient, FrameworkAnswerReader
from memory_benchmark.runners.prediction import run_predictions
from memory_benchmark.storage import RunContext

pytestmark = pytest.mark.integration


def test_cli_subcommands_run_id_safety_and_streaming_guards(tmp_path: Path) -> None:
    first = generate_run_id("locomo", "http")
    second = generate_run_id("locomo", "http")
    assert first != second
    assert first.startswith("locomo_http_")

    existing = tmp_path / "occupied_run"
    existing.mkdir()
    (existing / "manifest.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="already exists"):
        _prepare_run_directory(tmp_path, "occupied_run")

    parser = _build_parser()
    assert parser.parse_args(["--smoke"]).subcommand == "run"
    assert parser.parse_args(["ingest", "--smoke"]).subcommand == "ingest"
    assert parser.parse_args(["query", "--smoke"]).subcommand == "query"
    assert parser.parse_args(["eval", "--run-dir", str(tmp_path), "--metrics", "f1"]).subcommand == "eval"
    assert parser.parse_args(["answer", "--run-dir", str(tmp_path)]).subcommand == "answer"
    assert parser.parse_args(["aggregate", "--runs", str(tmp_path)]).subcommand == "aggregate"
    assert parser.parse_args(["run", "-b", "all", "--smoke", "-w", "2"]).max_workers == 2

    assert cli_main(["ingest", "-b", "halumem"]) == 2
    assert cli_main(["query", "-b", "halumem", "--run-id", "some-run"]) == 2


def test_cli_staged_ingest_query_eval_and_open_domain_stays_unmapped(tmp_path: Path) -> None:
    root = str(tmp_path)
    assert cli_main(["ingest", "--smoke", "-b", "locomo", "-m", "mock", "--run-id", "staged_smoke", "--project-root", root]) == 0
    assert cli_main(["query", "--smoke", "-b", "locomo", "-m", "mock", "--mock-llm", "--run-id", "staged_smoke", "--project-root", root]) == 0
    assert cli_main(["eval", "--run-dir", str(tmp_path / "outputs" / "staged_smoke"), "--metrics", "f1"]) == 0

    dataset = Dataset(
        dataset_name="locomo",
        conversations=[
            Conversation(
                conversation_id="c1",
                sessions=[Session(session_id="s1", turns=[Turn("t1", "user", "I collect comic books.")])],
                questions=[
                    Question(
                        question_id="q1",
                        conversation_id="c1",
                        text="What does user collect?",
                        category="3",
                        capability=None,
                    )
                ],
                gold_answers={"q1": GoldAnswerInfo("q1", "comic books")},
            )
        ],
    )
    run_ctx = RunContext.create("run_eval_cli", "locomo", "mock", "fake", tmp_path / "outputs")
    run_predictions(dataset, MockMemoryProvider(), run_ctx, answer_reader=FrameworkAnswerReader(client=FakeAnswerLLMClient("comic books")))
    assert cli_main(["eval", "--run-dir", str(run_ctx.run_dir), "-b", "locomo", "--metrics", "f1", "-w", "2"]) == 0
    summary_data = json.loads((run_ctx.run_dir / "summaries" / "summary.f1.json").read_text(encoding="utf-8"))
    assert summary_data["category_breakdown"][0]["category"] == "3"
    assert "capability_breakdown" not in summary_data


@contextmanager
def _local_smoke_http_env(
    *,
    memory_mode: str = "echo",
    answer_text: str = "B",
    judge_payload: str = '{"reason": "evaluated cleanly", "verdict": "CORRECT"}',
    equiv_payload: str = "NO",
    equiv_status: int = 200,
) -> Iterator[tuple[str, str, dict[str, int]]]:
    """同时拉起本地 ThreadingHTTP Memory Server 与本地 OpenAI /v1/chat/completions 测试服务。"""
    lock = threading.Lock()
    counts = {"ingest": 0, "retrieve": 0, "answer_llm": 0, "judge_llm": 0, "judge_equiv": 0}
    store: dict[str, list[str]] = {}
    seen_batches: set[tuple[str, str]] = set()

    class _MemHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8"))
            iso_key = str(body["isolation_key"])
            if self.path == "/ingest":
                sid = str(body["session"]["session_id"])
                with lock:
                    counts["ingest"] += 1
                    if (iso_key, sid) not in seen_batches:
                        seen_batches.add((iso_key, sid))
                        bucket = store.setdefault(iso_key, [])
                        bucket.extend(f"{t['speaker']}: {t['content']}" for t in body["session"]["turns"])
                self._write(200, {"code": 200, "message": "ok", "data": None, "latency_ms": 1.0})
                return
            if self.path == "/retrieve":
                with lock:
                    counts["retrieve"] += 1
                    lines = list(store.get(iso_key, []))
                if memory_mode == "missing_formatted_memory":
                    self._write(200, {"code": 200, "message": "ok", "data": {"wrong_key": "x"}, "latency_ms": 1.0})
                    return
                mem_text = "" if memory_mode == "empty" else "\n".join(lines)
                self._write(200, {"code": 200, "message": "ok", "data": {"formatted_memory": mem_text}, "latency_ms": 1.0})
                return
            self._write(404, {"code": 404, "message": "not found"})

        def _write(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    class _OpenAIHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8"))
            messages = body.get("messages") or []
            sys_msg = str(messages[0].get("content", "")) if messages and messages[0].get("role") == "system" else ""
            is_json_judge = isinstance(body.get("response_format"), dict)
            is_equiv_judge = (not is_json_judge) and ("snippets describe the same event/fact" in sys_msg.lower())
            with lock:
                if is_json_judge:
                    counts["judge_llm"] += 1
                    content = judge_payload
                elif is_equiv_judge:
                    counts["judge_equiv"] += 1
                    if equiv_status != 200:
                        err_raw = json.dumps({"error": {"message": "equiv endpoint error"}}).encode("utf-8")
                        self.send_response(equiv_status)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(err_raw)))
                        self.end_headers()
                        self.wfile.write(err_raw)
                        return
                    content = equiv_payload
                else:
                    counts["answer_llm"] += 1
                    content = answer_text
            raw = json.dumps(
                {
                    "id": "chatcmpl-local",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": body.get("model", "local-fake"),
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    mem_server = ThreadingHTTPServer(("127.0.0.1", 0), _MemHandler)
    llm_server = ThreadingHTTPServer(("127.0.0.1", 0), _OpenAIHandler)
    t_mem = threading.Thread(target=mem_server.serve_forever, daemon=True)
    t_llm = threading.Thread(target=llm_server.serve_forever, daemon=True)
    t_mem.start()
    t_llm.start()
    try:
        yield f"http://127.0.0.1:{mem_server.server_port}", f"http://127.0.0.1:{llm_server.server_port}/v1", counts
    finally:
        mem_server.shutdown()
        mem_server.server_close()
        llm_server.shutdown()
        llm_server.server_close()


@pytest.mark.parametrize("workers", [1, 2])
def test_cli_run_all_smoke_serial_and_concurrent_over_real_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    workers: int,
) -> None:
    """用本地 HTTP Memory Server + 本地 OpenAI Stub 跑通五基准 12 题固定 smoke（w=1 与 w=2）。"""
    with _local_smoke_http_env(
        memory_mode="echo",
        answer_text="wrong-freeform-answer",
        judge_payload='{"reason": "factual mismatch", "verdict": "WRONG"}',
    ) as (mem_url, llm_url, counts):
        monkeypatch.setenv("API_KEY", "sk-local-test")
        monkeypatch.setenv("BASE_URL", llm_url)
        rc = cli_main(
            [
                "run",
                "-b",
                "all",
                "--smoke",
                "-u",
                mem_url,
                "-w",
                str(workers),
                "--run-id",
                f"smoke_suite_w{workers}",
                "--project-root",
                str(tmp_path),
            ]
        )

    assert rc == 0
    captured = capsys.readouterr()
    stdout_payload = json.loads(captured.out)
    assert stdout_payload["suite_run_id"] == f"smoke_suite_w{workers}"
    assert set(stdout_payload["benchmarks"].keys()) == {"locomo", "longmemeval", "beam", "membench", "halumem"}
    assert "\x1b[" not in captured.err
    assert "\r" not in captured.err
    assert "sk-local-test" not in captured.err and "sk-local-test" not in captured.out
    assert counts["answer_llm"] == 12
    # LoCoMo(2) + LongMemEval(5) + BEAM(4 rubric items) + HaluMem(2) = 13 JSON Judge 调用
    assert counts["judge_llm"] == 13
    # BEAM event_ordering 1 行非空答句 * 2 参考事件 = 2 次等价判断调用
    assert counts["judge_equiv"] == 2
    assert counts["ingest"] == 14
    assert counts["retrieve"] == 12

    beam_native_path = (
        tmp_path
        / "outputs"
        / f"smoke_suite_w{workers}__beam"
        / "summaries"
        / "native_report.llm_judge.json"
    )
    beam_native = json.loads(beam_native_path.read_text(encoding="utf-8"))
    assert "six_capability_breakdown" not in beam_native
    assert "event_ordering_metrics" in beam_native["scores"]

    agg_path = tmp_path / "outputs" / f"smoke_suite_w{workers}_aggregate.json"
    assert agg_path.is_file()
    agg = json.loads(agg_path.read_text(encoding="utf-8"))
    assert agg["formal_eligible"] is False
    assert agg["provisional"] is True
    assert agg["question_counts"]["expected_mapped_questions"] == 12


def test_smoke_tolerates_wrong_empty_and_undecidable_but_fails_protocol_and_judge_parse_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """冒烟验证：合法空记忆/错误答案/UNDECIDABLE 通过（后者提示）；协议错误/裁判无法解析/保存冲突失败。"""
    # 1. 合法空记忆 + 错误答案 + UNDECIDABLE 裁判（单 LoCoMo smoke）-> 返回 0 且 stderr 有提示
    with _local_smoke_http_env(
        memory_mode="empty",
        answer_text="totally wrong",
        judge_payload='{"reason": "cannot decide from empty context", "verdict": "UNDECIDABLE"}',
    ) as (mem_url, llm_url, _):
        monkeypatch.setenv("API_KEY", "sk-local-test")
        monkeypatch.setenv("BASE_URL", llm_url)
        rc_ok = cli_main(
            ["run", "-b", "locomo", "--smoke", "-u", mem_url, "--run-id", "smoke_undecidable", "--project-root", str(tmp_path)]
        )
    assert rc_ok == 0
    assert "UNDECIDABLE" in capsys.readouterr().err

    # 2. 协议错误（缺少 formatted_memory 字段 -> 502）-> 非零退出
    with _local_smoke_http_env(memory_mode="missing_formatted_memory") as (mem_url, llm_url, _):
        monkeypatch.setenv("API_KEY", "sk-local-test")
        monkeypatch.setenv("BASE_URL", llm_url)
        rc_proto = cli_main(
            ["run", "-b", "locomo", "--smoke", "-u", mem_url, "--run-id", "smoke_proto_err", "--project-root", str(tmp_path)]
        )
    assert rc_proto != 0

    # 3. Judge 返回无法解析垃圾文本 -> JUDGE_ERROR -> 非零退出
    with _local_smoke_http_env(memory_mode="echo", judge_payload="unparseable garbage output") as (mem_url, llm_url, _):
        monkeypatch.setenv("API_KEY", "sk-local-test")
        monkeypatch.setenv("BASE_URL", llm_url)
        rc_parse = cli_main(
            ["run", "-b", "locomo", "--smoke", "-u", mem_url, "--run-id", "smoke_judge_err", "--project-root", str(tmp_path)]
        )
    assert rc_parse == 1

    # 4. 重复 run_id 目录拒写 -> 非零退出
    rc_dup = cli_main(
        ["run", "-b", "locomo", "--smoke", "-m", "mock", "--mock-llm", "--metrics", "f1", "--run-id", "smoke_undecidable", "--project-root", str(tmp_path)]
    )
    assert rc_dup == 2

    # 5. BEAM event_ordering 等价对齐调用失败 -> 记录错误、标 provisional 并返回非零退出码
    monkeypatch.setattr("memory_benchmark.evaluators.llm_judge.time.sleep", lambda *_: None)
    with _local_smoke_http_env(
        memory_mode="echo",
        answer_text="Event A happened first",
        judge_payload='{"score": 1.0, "reason": "rubric ok"}',
        equiv_status=500,
    ) as (mem_url, llm_url, _):
        monkeypatch.setenv("API_KEY", "sk-local-test")
        monkeypatch.setenv("BASE_URL", llm_url)
        rc_eo = cli_main(
            ["run", "-b", "beam", "--smoke", "-u", mem_url, "--run-id", "smoke_beam_eo_err", "--project-root", str(tmp_path)]
        )
    assert rc_eo == 1
    assert "event_ordering alignment" in capsys.readouterr().err
    eo_run_dir = tmp_path / "outputs" / "smoke_beam_eo_err"
    eo_summary = json.loads((eo_run_dir / "summaries" / "summary.llm_judge.json").read_text(encoding="utf-8"))
    assert eo_summary["provisional"] is True
    assert eo_summary["event_ordering_error_count"] == 1
    assert eo_summary["event_ordering_metrics"]["error_count"] == 1
    assert eo_summary["mean_score"] == pytest.approx(1.0)
    eo_native = json.loads((eo_run_dir / "summaries" / "native_report.llm_judge.json").read_text(encoding="utf-8"))
    assert eo_native["provisional"] is True
    assert eo_native["formal_eligible"] is False
    assert eo_native["question_counts"]["event_ordering_error_count"] == 1


def test_documentation_links_and_paths_never_drift() -> None:
    """公开 README 与技术指南里的相对链接和代码路径必须在仓库中真实存在。"""
    repo_root = Path(__file__).resolve().parents[1]
    docs_to_check = [
        repo_root / "README.md",
        repo_root / "README_zh.md",
        repo_root / "docs" / "testing.md",
    ]
    guide_dir = repo_root / "docs" / "guide"
    if guide_dir.is_dir():
        docs_to_check.extend(sorted(guide_dir.glob("*.md")))

    link_pattern = re.compile(r"(?<![A-Za-z0-9_])\[[^\]]+\]\(([^)#\s]+)(?:#[^)]*)?\)")
    code_path_pattern = re.compile(r"`((?:src/memory_benchmark|configs)/[A-Za-z0-9_./-]+)`")

    for doc_path in docs_to_check:
        assert doc_path.exists(), f"Missing doc: {doc_path}"
        text = doc_path.read_text(encoding="utf-8")
        for match in link_pattern.finditer(text):
            raw_target = match.group(1).strip()
            if raw_target.startswith(("http://", "https://", "mailto:", "file://")):
                continue
            resolved = (doc_path.parent / raw_target).resolve()
            assert resolved.exists(), f"Stale link in {doc_path.relative_to(repo_root)} -> '{raw_target}'"
        for match in code_path_pattern.finditer(text):
            rel_path = match.group(1)
            assert (repo_root / rel_path).exists(), f"Stale code path `{rel_path}` in {doc_path.relative_to(repo_root)}"
