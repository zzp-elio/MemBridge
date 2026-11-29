"""Mem0 OSS 参考 Wrapper 离线契约、持久幂等、并发隔离及静态 ingest --resume 端到端测试。"""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import sys
import threading
from typing import Any, Iterator

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from integrations.mem0.service import (  # noqa: E402
    Mem0BridgeService,
    Mem0WrapperSettings,
    SQLiteSuccessStore,
)
from memory_benchmark.__main__ import main as cli_main  # noqa: E402
from memory_benchmark.core import (  # noqa: E402
    HttpMemoryProvider,
    IngestRequest,
    RetrieveRequest,
    Session,
    Turn,
)

pytestmark = pytest.mark.integration


class _FakeMem0Backend:
    """线程安全的 Mem0 `Memory` 离线替身：校验官方 SDK 调用签名与隔离。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.memories_by_user: dict[str, list[dict[str, Any]]] = {}
        self.add_calls: list[dict[str, Any]] = []
        self.search_calls: list[dict[str, Any]] = []
        self.fail_on_session_substring: str | None = None
        self.barrier: threading.Barrier | None = None
        self.active_cross_key_adds = 0
        self.max_parallel_adds = 0

    def add(
        self,
        messages: list[dict[str, str]],
        *,
        user_id: str | None = None,
        infer: bool = True,
    ) -> dict[str, Any]:
        assert user_id is not None
        assert infer is True
        if self.fail_on_session_substring and any(
            self.fail_on_session_substring in str(m.get("content", ""))
            for m in messages
        ):
            raise RuntimeError("simulated mem0 add LLM error")

        if self.barrier is not None:
            with self.lock:
                self.active_cross_key_adds += 1
                self.max_parallel_adds = max(
                    self.max_parallel_adds,
                    self.active_cross_key_adds,
                )
            try:
                self.barrier.wait(timeout=3.0)
            finally:
                with self.lock:
                    self.active_cross_key_adds -= 1

        with self.lock:
            self.add_calls.append(
                {
                    "user_id": user_id,
                    "infer": infer,
                    "messages": [dict(m) for m in messages],
                }
            )
            bucket = self.memories_by_user.setdefault(user_id, [])
            created: list[dict[str, Any]] = []
            for idx, msg in enumerate(messages):
                fact = str(msg.get("content") or "")
                record = {
                    "id": f"mem-{len(bucket) + idx}",
                    "memory": fact,
                    "created_at": "2099-12-31T23:59:59Z",
                }
                bucket.append(record)
                created.append(record)
            return {"results": created}

    def search(
        self,
        query: str,
        *,
        top_k: int = 20,
        filters: dict[str, Any] | None = None,
        threshold: float = 0.1,
    ) -> dict[str, Any]:
        assert isinstance(filters, dict) and "user_id" in filters
        user_id = str(filters["user_id"])
        with self.lock:
            self.search_calls.append(
                {
                    "query": query,
                    "top_k": top_k,
                    "filters": dict(filters),
                    "threshold": threshold,
                }
            )
            if "trigger_search_error" in query:
                raise RuntimeError("simulated mem0 search failure")
            items = list(self.memories_by_user.get(user_id, []))
        return {"results": items[:top_k]}


@contextmanager
def _mem0_http_server(service: Mem0BridgeService) -> Iterator[str]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                status, body = service.handle_health()
                self._send(status, body)
                return
            self._send(404, {"code": 404, "message": "not found", "data": None})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                self._send(400, {"code": 400, "message": "Invalid JSON body", "data": None})
                return

            if self.path == "/ingest":
                status, body = service.handle_ingest(payload)
                self._send(status, body)
                return
            if self.path == "/retrieve":
                status, body = service.handle_retrieve(payload)
                self._send(status, body)
                return
            self._send(404, {"code": 404, "message": "not found", "data": None})

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def _fake_openai_server() -> Iterator[str]:
    class _OpenAIHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8"))
            is_json_judge = isinstance(body.get("response_format"), dict)
            content = (
                '{"reason": "ok", "verdict": "WRONG", "score": 0.0}'
                if is_json_judge
                else "sample answer"
            )
            raw = json.dumps(
                {
                    "id": "chatcmpl-local",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": body.get("model", "local-fake"),
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _OpenAIHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()


def test_mem0_wrapper_contract_roles_timestamps_errors_and_sqlite_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "mem0_state" / "ingest_state.db"
    backend = _FakeMem0Backend()
    svc = Mem0BridgeService(
        memory=backend,
        settings=Mem0WrapperSettings(
            db_path=db_path,
            top_k=12,
            threshold=0.15,
            health_meta={"method": "mem0"},
        ),
    )

    try:
        with _mem0_http_server(svc) as url:
            provider = HttpMemoryProvider(base_url=url)

            # 1. 空白 / 含空格的 isolation_key 直接返回 400（避免进入 Mem0 抛出 500 ValueError）
            status_bad_ws, body_bad_ws = svc.handle_ingest(
                {
                    "isolation_key": "bad key",
                    "session": {"session_id": "s1", "turns": [{"speaker": "user", "content": "hi"}]},
                }
            )
            assert status_bad_ws == 400
            assert body_bad_ws["code"] == 400

            # 2. 完整 Session 一次 add、标准/具名 speaker、turn_time > session_time 优先级
            req_c1_s1 = IngestRequest(
                isolation_key="run1_c1",
                session=Session(
                    session_id="s1",
                    session_time="2023-05-08",
                    turns=[
                        Turn(turn_id="t1", speaker="Caroline", content="I went to Beijing.", turn_time=None),
                        Turn(turn_id="t2", speaker="user", content="How was it?", turn_time="2023-05-09T09:00"),
                        Turn(turn_id="t3", speaker="assistant", content="Great trip!", turn_time=None),
                    ],
                ),
            )
            res1 = provider.ingest(req_c1_s1)
            assert res1.is_success
            assert res1.message == "ok"
            assert len(backend.add_calls) == 1
            assert backend.add_calls[0]["user_id"] == "run1_c1"
            assert backend.add_calls[0]["infer"] is True
            assert backend.add_calls[0]["messages"] == [
                {"role": "user", "content": "[2023-05-08] Caroline: I went to Beijing."},
                {"role": "user", "content": "[2023-05-09T09:00] How was it?"},
                {"role": "assistant", "content": "[2023-05-08] Great trip!"},
            ]

            # 3. 检索：校验 filters/top_k/threshold，不以 created_at 冒充历史时间；空空间合法返回 ""
            ret1 = provider.retrieve(RetrieveRequest(isolation_key="run1_c1", query="Where did Caroline go?"))
            assert ret1.is_success
            assert ret1.data is not None
            assert "[2023-05-08] Caroline: I went to Beijing." in ret1.data.formatted_memory
            assert "2099-12-31" not in ret1.data.formatted_memory
            assert backend.search_calls[-1] == {
                "query": "Where did Caroline go?",
                "top_k": 12,
                "filters": {"user_id": "run1_c1"},
                "threshold": 0.15,
            }
            ret_empty = provider.retrieve(RetrieveRequest(isolation_key="run1_empty", query="Anything?"))
            assert ret_empty.is_success
            assert ret_empty.data is not None
            assert ret_empty.data.formatted_memory == ""

            # 4. SDK 异常明确传播且不登记成功表；随后修复即可正常写入
            backend.fail_on_session_substring = "failing payload"
            req_c1_s2 = IngestRequest(
                isolation_key="run1_c1",
                session=Session(
                    session_id="s2",
                    turns=[Turn(turn_id="t4", speaker="Melanie", content="This failing payload errors out")],
                ),
            )
            fail_res = provider.ingest(req_c1_s2)
            assert not fail_res.is_success
            assert fail_res.code == 500
            assert "simulated mem0 add LLM error" in fail_res.message

            backend.fail_on_session_substring = None
            retry_res = provider.ingest(req_c1_s2)
            assert retry_res.is_success
            assert retry_res.message == "ok"

            err_ret = provider.retrieve(RetrieveRequest(isolation_key="run1_c1", query="trigger_search_error"))
            assert not err_ret.is_success
            assert err_ret.code == 500
    finally:
        svc.close()

    # 5. 重启新建 Mem0BridgeService + SQLite：已成功批次直接返回 already processed，不调用 SDK
    svc_restarted = Mem0BridgeService(
        memory=backend,
        settings=Mem0WrapperSettings(db_path=db_path, top_k=12, threshold=0.15),
    )
    add_count_before_restart_replay = len(backend.add_calls)
    try:
        with _mem0_http_server(svc_restarted) as url2:
            provider2 = HttpMemoryProvider(base_url=url2)
            dup_res = provider2.ingest(
                IngestRequest(
                    isolation_key="run1_c1",
                    session=Session(
                        session_id="s1",
                        turns=[Turn(turn_id="t1", speaker="Caroline", content="I went to Beijing.")],
                    ),
                )
            )
            assert dup_res.is_success
            assert dup_res.message == "already processed"
            assert dup_res.data is None
            assert dup_res.latency_ms is not None and dup_res.latency_ms >= 0.0
            assert len(backend.add_calls) == add_count_before_restart_replay

            # 不同 isolation_key 使用相同 session_id 仍正常写入且完全隔离
            other_res = provider2.ingest(
                IngestRequest(
                    isolation_key="run1_c2",
                    session=Session(
                        session_id="s1",
                        turns=[Turn(turn_id="t1", speaker="Bob", content="I live in Tokyo.")],
                    ),
                )
            )
            assert other_res.is_success
            assert other_res.message == "ok"
            assert len(backend.add_calls) == add_count_before_restart_replay + 1

            c1_mem = provider2.retrieve(RetrieveRequest(isolation_key="run1_c1", query="Where?"))
            c2_mem = provider2.retrieve(RetrieveRequest(isolation_key="run1_c2", query="Where?"))
            assert c1_mem.data is not None and "Tokyo" not in c1_mem.data.formatted_memory
            assert c2_mem.data is not None and "Beijing" not in c2_mem.data.formatted_memory
    finally:
        svc_restarted.close()


def test_mem0_wrapper_cross_key_concurrency_and_membridge_static_ingest_resume_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "mem0_state" / "ingest_state.db"
    backend = _FakeMem0Backend()
    backend.barrier = threading.Barrier(2)
    svc = Mem0BridgeService(
        memory=backend,
        settings=Mem0WrapperSettings(db_path=db_path, top_k=20, threshold=0.1),
    )

    try:
        with _mem0_http_server(svc) as url:
            provider = HttpMemoryProvider(base_url=url)
            errors: list[Exception] = []
            results: list[Any] = []

            def _worker(iso_key: str, text: str) -> None:
                try:
                    results.append(
                        provider.ingest(
                            IngestRequest(
                                isolation_key=iso_key,
                                session=Session(
                                    session_id="s1",
                                    turns=[Turn(turn_id="t1", speaker="user", content=text)],
                                ),
                            )
                        )
                    )
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            t1 = threading.Thread(target=_worker, args=("iso_a", "alpha fact"))
            t2 = threading.Thread(target=_worker, args=("iso_b", "beta fact"))
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
            assert not errors
            assert len(results) == 2 and all(r.is_success for r in results)
            assert backend.max_parallel_adds == 2

            # 释放 Barrier，开始验证 MemBridge CLI static ingest 部分失败 -> ingest --resume -> query -> eval
            backend.barrier = None
            backend.fail_on_session_substring = "Melanie"  # smoke locomo 第一个会话包含 Caroline/Melanie

            run_id = "locomo_mem0_resume_e2e"
            rc_fail = cli_main(
                [
                    "ingest",
                    "-b",
                    "locomo",
                    "--smoke",
                    "-u",
                    url,
                    "--server-method",
                    "mem0",
                    "--server-version",
                    "2.0.4-oss",
                    "--run-id",
                    run_id,
                    "--project-root",
                    str(tmp_path),
                ]
            )
            assert rc_fail != 0
            manifest_mid = json.loads((tmp_path / "outputs" / run_id / "manifest.json").read_text(encoding="utf-8"))
            assert manifest_mid["run_mode"] == "ingest"
            assert manifest_mid["is_smoke"] is True
            assert manifest_mid["stages"]["ingest"]["status"] != "completed"
            add_calls_after_partial = len(backend.add_calls)
            assert add_calls_after_partial >= 1  # smoke_locomo_b (Alice/Bob) 成功入库并写入 SQLite

            # 恢复前 query 必须拒绝未完成 ingest
            rc_early_query = cli_main(
                [
                    "query",
                    "-b",
                    "locomo",
                    "--smoke",
                    "-u",
                    url,
                    "--mock-llm",
                    "--run-id",
                    run_id,
                    "--project-root",
                    str(tmp_path),
                ]
            )
            assert rc_early_query == 2

            # 修复服务端故障，显式执行 ingest --resume（省略 --server-method/--server-version 以继承原声明）
            backend.fail_on_session_substring = None
            rc_resume = cli_main(
                [
                    "ingest",
                    "--resume",
                    "-b",
                    "locomo",
                    "--smoke",
                    "-u",
                    url,
                    "--run-id",
                    run_id,
                    "--project-root",
                    str(tmp_path),
                ]
            )
            assert rc_resume == 0
            # smoke locomo 共 3 个 session；先前已有部分成功被服务端跳过，只补写剩余失败 session
            assert len(backend.add_calls) == add_calls_after_partial + 2

            manifest_resumed = json.loads((tmp_path / "outputs" / run_id / "manifest.json").read_text(encoding="utf-8"))
            assert manifest_resumed["stages"]["ingest"]["status"] == "completed"
            assert manifest_resumed["stages"]["ingest"]["resumed"] is True
            assert manifest_resumed["stages"]["ingest"]["resume_count"] == 1
            assert manifest_resumed["memory_server"]["declared_method"] == "mem0"
            assert manifest_resumed["memory_server"]["declared_version"] == "2.0.4-oss"

            # 已完成的 ingest 再次 --resume 必须被拒绝
            rc_double_resume = cli_main(
                [
                    "ingest",
                    "--resume",
                    "-b",
                    "locomo",
                    "--smoke",
                    "-u",
                    url,
                    "--run-id",
                    run_id,
                    "--project-root",
                    str(tmp_path),
                ]
            )
            assert rc_double_resume == 2

            # 恢复完成后可正常执行 query 与 eval
            assert (
                cli_main(
                    [
                        "query",
                        "-b",
                        "locomo",
                        "--smoke",
                        "-u",
                        url,
                        "--mock-llm",
                        "--run-id",
                        run_id,
                        "--project-root",
                        str(tmp_path),
                    ]
                )
                == 0
            )
            assert (
                cli_main(
                    [
                        "eval",
                        "--run-dir",
                        str(tmp_path / "outputs" / run_id),
                        "--metrics",
                        "f1",
                    ]
                )
                == 0
            )

            # 同一个服务配合五基准 12 题全套 --smoke 正常跑通
            with _fake_openai_server() as llm_url:
                monkeypatch.setenv("API_KEY", "sk-local-test")
                monkeypatch.setenv("BASE_URL", llm_url)
                rc_suite = cli_main(
                    [
                        "run",
                        "-b",
                        "all",
                        "--smoke",
                        "-u",
                        url,
                        "--server-method",
                        "mem0",
                        "--server-version",
                        "2.0.4-oss",
                        "-w",
                        "2",
                        "--run-id",
                        "mem0_smoke_all",
                        "--project-root",
                        str(tmp_path),
                    ]
                )
            assert rc_suite == 0
    finally:
        svc.close()


def test_mem0_wrapper_sqlite_synchronous_full_and_rollback_on_persist_failure(tmp_path: Path) -> None:
    """校验 SQLite 启用 synchronous=FULL，以及成功登记异常时的事务回滚与明确 500 错误返回。"""
    db_path = tmp_path / "mem0_state" / "ingest_state.db"
    store = SQLiteSuccessStore(db_path)
    try:
        # SQLite PRAGMA synchronous=FULL 对应整数值 2
        assert store._conn.execute("PRAGMA synchronous").fetchone() == (2,)

        # 1. 模拟 SQLite 写入阶段失败：必须 rollback 且不残留未决事务
        store._conn.execute(
            """
            CREATE TRIGGER abort_insert
            BEFORE INSERT ON ingested_sessions
            BEGIN
                SELECT RAISE(ABORT, 'simulated sqlite write failure');
            END;
            """
        )
        store._conn.commit()

        backend = _FakeMem0Backend()
        svc = Mem0BridgeService(
            memory=backend,
            settings=Mem0WrapperSettings(db_path=db_path, top_k=10, threshold=0.1),
            store=store,
        )
        with _mem0_http_server(svc) as url:
            provider = HttpMemoryProvider(base_url=url)
            res = provider.ingest(
                IngestRequest(
                    isolation_key="rollback_iso",
                    session=Session(
                        session_id="s_fail_persist",
                        turns=[Turn(turn_id="t1", speaker="user", content="Persisted check")],
                    ),
                )
            )
            assert not res.is_success
            assert res.code == 500
            assert "Failed to record ingest completion" in res.message
            assert "simulated sqlite write failure" in res.message
            assert store._conn.in_transaction is False
            assert not store.contains("rollback_iso", "s_fail_persist")

            # 移除触发器后同一连接可继续正常写入（未被损坏的事务锁死）
            store._conn.execute("DROP TRIGGER abort_insert")
            store._conn.commit()
            res_ok = provider.ingest(
                IngestRequest(
                    isolation_key="rollback_iso",
                    session=Session(
                        session_id="s_fail_persist",
                        turns=[Turn(turn_id="t1", speaker="user", content="Persisted check")],
                    ),
                )
            )
            assert res_ok.is_success
            assert res_ok.message == "ok"
            assert store.contains("rollback_iso", "s_fail_persist")

        # 2. 模拟 commit 阶段异常：同样触发 rollback 并向上抛出
        class _FailCommitConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self.inner = inner
                self.rolled_back = False

            def execute(self, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
                return self.inner.execute(*args, **kwargs)

            def commit(self) -> None:
                raise sqlite3.OperationalError("simulated disk full during commit")

            def rollback(self) -> None:
                self.rolled_back = True
                self.inner.rollback()

        wrapped_conn = _FailCommitConn(store._conn)
        original_conn = store._conn
        store._conn = wrapped_conn  # type: ignore[assignment]
        try:
            with pytest.raises(sqlite3.OperationalError, match="simulated disk full during commit"):
                store.mark_completed("rollback_iso", "s_fail_commit")
            assert wrapped_conn.rolled_back is True
            assert original_conn.in_transaction is False
        finally:
            store._conn = original_conn
        assert not store.contains("rollback_iso", "s_fail_commit")
    finally:
        store.close()


def test_locomo_smoke_session_time_reaches_http_payload_and_mem0_messages(tmp_path: Path) -> None:
    """离线链路捕获：smoke_locomo_b 原生 session_1_date_time 确实经过 HTTP /ingest 与 Wrapper 拼入时间前缀。"""
    from memory_benchmark.benchmark_adapters import LoCoMoAdapter, smoke_fixtures_root

    ds = LoCoMoAdapter(smoke_fixtures_root()).load()
    locomo_b = next(c for c in ds.conversations if c.conversation_id == "smoke_locomo_b")
    assert locomo_b.sessions[0].session_time == "10:00 am on 3 June, 2023"

    mem = _FakeMem0Backend()
    svc = Mem0BridgeService(
        memory=mem,
        settings=Mem0WrapperSettings(db_path=tmp_path / "cap_state.db"),
    )
    captured_http_bodies: list[dict[str, Any]] = []
    try:
        def _capture_transport(url: str, payload: dict[str, Any], timeout: float | None) -> dict[str, Any]:
            assert url.endswith("/ingest")
            captured_http_bodies.append(payload)
            return svc.handle_ingest(payload)[1]

        provider = HttpMemoryProvider("http://127.0.0.1:8002", transport=_capture_transport)
        res = provider.ingest(IngestRequest(isolation_key="cap_smoke_locomo_b", session=locomo_b.sessions[0]))
        assert res.is_success
    finally:
        svc.close()

    assert len(captured_http_bodies) == 1
    assert captured_http_bodies[0]["session"]["session_time"] == "10:00 am on 3 June, 2023"
    assert len(mem.add_calls) == 1
    assert mem.add_calls[0]["messages"][0] == {
        "role": "user",
        "content": "[10:00 am on 3 June, 2023] Bob: I moved to Seattle yesterday to start my new engineering job.",
    }
