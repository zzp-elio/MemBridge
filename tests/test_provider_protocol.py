"""核心协议契约测试 (`MemoryProvider`、`Result[T]` 与 HTTP 白名单)。

验证：
1. 泛型 `Result[T]` 成功 (`code=200`) 与失败 (`code != 200`) 封装，以及 `latency_ms` 缺失语义；
2. `IngestRequest` 与 `RetrieveRequest` 严格字段白名单（不透传 metadata、private_metadata、images、top_k、question_id 等），保留具名 speaker 与时间；
3. `MemoryProvider` 抽象接口仅包含 `ingest` 与 `retrieve` 两个方法，无 Coordinator 入口；
4. `HttpMemoryProvider` 对空字符串记忆、缺失/非字符串 `formatted_memory`、HTTP/业务异常、以及读写路径差异化重试的契约；
5. `MockMemoryProvider` 与 `examples/memory_server.py` 基于 `(isolation_key, session_id)` 的幂等去重与真实 loopback HTTP 往返。
"""

from __future__ import annotations

import importlib
import inspect
import io
import json
from pathlib import Path
import sys
import threading
from typing import Any
import urllib.error

import pytest

from memory_benchmark.__main__ import _build_parser
from memory_benchmark.core import (
    HttpMemoryProvider,
    ImageRef,
    IngestRequest,
    MemoryProvider,
    MockMemoryProvider,
    Result,
    RetrievePayload,
    RetrieveRequest,
    Session,
    Turn,
)
from memory_benchmark.core.provider_protocol import _default_urllib_transport


def _sample_session() -> Session:
    return Session(
        session_id="sess-1",
        session_time="2026-05-01T10:00:00",
        start_time="2026-05-01T10:00:00",
        end_time="2026-05-01T10:05:00",
        metadata={"source": "unit-test"},
        private_metadata={"internal_flag": True},
        turns=[
            Turn(
                turn_id="t1",
                speaker="Caroline",
                content="I moved to Seattle last month.",
                turn_time="2026-05-01T10:00:10",
                images=[ImageRef(image_id="img1", caption="Seattle skyline")],
                metadata={"dia_id": "D1:1"},
            ),
            Turn(
                turn_id="t2",
                speaker="Melanie",
                content="Got it! How do you like Seattle?",
                turn_time=None,
            ),
        ],
    )


def test_result_envelope_ok_and_fail_contracts() -> None:
    """验证泛型 Result[T] 的成功与异常状态封装。"""
    ok_res = Result.ok(RetrievePayload(formatted_memory="Caroline lives in Seattle."), latency_ms=12.5)
    assert ok_res.code == 200
    assert ok_res.is_success is True
    assert ok_res.data == RetrievePayload(formatted_memory="Caroline lives in Seattle.")
    assert ok_res.latency_ms == 12.5
    assert ok_res.to_dict() == {
        "code": 200,
        "message": "ok",
        "data": {"formatted_memory": "Caroline lives in Seattle."},
        "latency_ms": 12.5,
    }

    fail_res: Result[RetrievePayload] = Result.fail(code=504, message="Gateway Timeout", latency_ms=60000.0)
    assert fail_res.code == 504
    assert fail_res.is_success is False
    assert fail_res.data is None


def test_memory_provider_has_only_ingest_and_retrieve_methods() -> None:
    """验证中间层接口 MemoryProvider 仅暴露 ingest 与 retrieve 两个抽象方法。"""
    abstract_methods = set(getattr(MemoryProvider, "__abstractmethods__", set()))
    assert abstract_methods == {"ingest", "retrieve"}

    public_methods = [
        name
        for name, _ in inspect.getmembers(MemoryProvider, predicate=inspect.isfunction)
        if not name.startswith("_")
    ]
    assert sorted(public_methods) == ["ingest", "retrieve"]


def test_coordinator_and_top_k_have_no_runtime_entrypoints() -> None:
    """Coordinator 模块与 CLI top_k 参数已完全移除。"""
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("memory_benchmark.coordinator")

    parser = _build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["run", "--top-k", "5"])

    assert not hasattr(IngestRequest, "metadata")
    assert not hasattr(RetrieveRequest, "top_k")
    assert not hasattr(RetrieveRequest, "question_id")
    assert not hasattr(Turn, "normalized_role")


def test_http_requests_enforce_strict_json_whitelist_and_preserve_speaker_and_time() -> None:
    """严格校验 /ingest 与 /retrieve JSON 字段白名单，保留具名 speaker 与时间语义。"""
    session = _sample_session()
    ingest_payload = IngestRequest(isolation_key="run1_conv1", session=session).to_dict()

    assert set(ingest_payload.keys()) == {"isolation_key", "session"}
    assert set(ingest_payload["session"].keys()) == {"session_id", "session_time", "turns"}
    assert ingest_payload["session"]["session_time"] == "2026-05-01T10:00:00"
    assert ingest_payload["session"]["turns"] == [
        {
            "turn_id": "t1",
            "speaker": "Caroline",
            "content": "I moved to Seattle last month.",
            "turn_time": "2026-05-01T10:00:10",
        },
        {
            "turn_id": "t2",
            "speaker": "Melanie",
            "content": "Got it! How do you like Seattle?",
            "turn_time": None,
        },
    ]

    retrieve_payload = RetrieveRequest(
        isolation_key="run1_conv1",
        query="Where does Caroline live?",
        question_time=None,
    ).to_dict()
    assert retrieve_payload == {
        "isolation_key": "run1_conv1",
        "query": "Where does Caroline live?",
        "question_time": None,
    }


def test_mock_memory_provider_round_trip_and_session_idempotency() -> None:
    """验证 MockMemoryProvider 空间隔离、空记忆返回与 (isolation_key, session_id) 幂等去重。"""
    provider = MockMemoryProvider()
    req = IngestRequest(isolation_key="iso-A", session=_sample_session())
    first = provider.ingest(req)
    assert first.is_success

    second = provider.ingest(req)
    assert second.is_success
    assert second.message == "duplicate ingest ignored"
    assert len(provider.turns_by_key["iso-A"]) == 2

    ret_res = provider.retrieve(
        RetrieveRequest(isolation_key="iso-A", query="Where did Caroline move?")
    )
    assert ret_res.code == 200
    assert ret_res.data is not None
    assert "Caroline: I moved to Seattle last month." in ret_res.data.formatted_memory

    other_res = provider.retrieve(
        RetrieveRequest(isolation_key="iso-B", query="Where did Caroline move?")
    )
    assert other_res.code == 200
    assert other_res.data == RetrievePayload(formatted_memory="")


def test_http_memory_provider_retrieve_empty_invalid_and_error_contracts() -> None:
    """空字符串记忆合法，缺失/非字符串失败，HTTP/业务错误与 latency_ms 缺失明确传播。"""
    # 1. 空字符串合法
    ok_empty = HttpMemoryProvider(
        base_url="http://localhost:9000",
        transport=lambda _u, _p, _t: {"code": 200, "message": "ok", "data": {"formatted_memory": ""}},
    ).retrieve(RetrieveRequest(isolation_key="iso-1", query="anything"))
    assert ok_empty.is_success
    assert ok_empty.data == RetrievePayload(formatted_memory="")
    assert ok_empty.latency_ms is None

    # 2. 缺失或非字符串 formatted_memory（含裸字符串 data）均判协议错误 502
    for bad_resp in (
        {"code": 200, "data": None},
        {"code": 200, "data": "bare string"},
        {"code": 200, "data": {"memory": "wrong key"}},
        {"code": 200, "data": {"formatted_memory": None}},
        {"code": 200, "data": {"formatted_memory": 123}},
        {"code": 200, "data": {"formatted_memory": "ok"}, "latency_ms": -1},
    ):
        res = HttpMemoryProvider(
            base_url="http://localhost:9000",
            transport=lambda _u, _p, _t, r=bad_resp: r,
        ).retrieve(RetrieveRequest(isolation_key="iso-1", query="q"))
        assert res.code == 502
        assert res.data is None

    # 3. 业务与 HTTP 异常显式返回 fail
    biz_err = HttpMemoryProvider(
        base_url="http://localhost:9000",
        transport=lambda _u, _p, _t: {"code": 500, "message": "db write failed", "data": None, "latency_ms": 12.0},
    ).ingest(IngestRequest(isolation_key="iso-1", session=_sample_session()))
    assert not biz_err.is_success
    assert biz_err.code == 500
    assert biz_err.message == "db write failed"
    assert biz_err.latency_ms == 12.0


def test_default_urllib_transport_override_false_code_200_on_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 HTTP 状态码为 500 时，即使 JSON body 含有 code: 200，也坚决返回 500 失败且不重试。"""
    attempts = 0

    def fake_urlopen(req: Any, timeout: float | None = None) -> Any:
        nonlocal attempts
        attempts += 1
        assert "Idempotency-Key" not in req.headers
        fp = io.BytesIO(b'{"code": 200, "message": "misreported ok", "data": null}')
        raise urllib.error.HTTPError(
            url="http://memory.local/ingest",
            code=500,
            msg="Internal Server Error",
            hdrs={},  # type: ignore[arg-type]
            fp=fp,
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    res = _default_urllib_transport(
        "http://memory.local/ingest",
        {"isolation_key": "k"},
        timeout_seconds=5.0,
        retry_on_ambiguous_result=False,
    )
    assert attempts == 1
    assert res["code"] == 500


def test_ingest_and_retrieve_retry_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证写入不盲目重试可能已提交的超时，只读检索与明确未提交过载有限重试。"""
    monkeypatch.setattr("time.sleep", lambda _s: None)

    # 1. HTTP 429 在写入和检索路径都会进行有限重试
    attempts_429 = 0

    def fake_429(req: Any, timeout: float | None = None) -> Any:
        nonlocal attempts_429
        attempts_429 += 1
        fp = io.BytesIO(b'{"code": 429, "message": "rate limited"}')
        raise urllib.error.HTTPError(
            url=req.full_url, code=429, msg="Too Many Requests", hdrs={}, fp=fp  # type: ignore[arg-type]
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_429)
    provider = HttpMemoryProvider("http://memory.local", timeout_seconds=5.0, max_retries=3)
    res_429 = provider.ingest(IngestRequest(isolation_key="iso", session=_sample_session()))
    assert attempts_429 == 3
    assert res_429.code == 429

    # 2. TimeoutError：ingest 默认不重试（避免重复写入），retrieve 重试 3 次
    ingest_timeout_attempts = 0

    def fake_timeout(req: Any, timeout: float | None = None) -> Any:
        nonlocal ingest_timeout_attempts
        ingest_timeout_attempts += 1
        raise TimeoutError("read timed out")

    monkeypatch.setattr("urllib.request.urlopen", fake_timeout)
    res_ingest_to = provider.ingest(IngestRequest(isolation_key="iso", session=_sample_session()))
    assert ingest_timeout_attempts == 1
    assert res_ingest_to.code == 504

    retrieve_timeout_attempts = 0

    def fake_retrieve_timeout(req: Any, timeout: float | None = None) -> Any:
        nonlocal retrieve_timeout_attempts
        retrieve_timeout_attempts += 1
        raise TimeoutError("read timed out")

    monkeypatch.setattr("urllib.request.urlopen", fake_retrieve_timeout)
    res_ret_to = provider.retrieve(RetrieveRequest(isolation_key="iso", query="where?"))
    assert retrieve_timeout_attempts == 3
    assert res_ret_to.code == 504

    # 3. ConnectionRefusedError：TCP 建连失败未送达服务端，ingest 也可安全重试
    refused_attempts = 0

    def fake_refused(req: Any, timeout: float | None = None) -> Any:
        nonlocal refused_attempts
        refused_attempts += 1
        raise urllib.error.URLError(ConnectionRefusedError("Connection refused"))

    monkeypatch.setattr("urllib.request.urlopen", fake_refused)
    res_refused = provider.ingest(IngestRequest(isolation_key="iso", session=_sample_session()))
    assert refused_attempts == 3
    assert res_refused.code == 503


def test_examples_minimal_memory_server_real_http_socket_roundtrip() -> None:
    """验证 examples/memory_server.py 能够响应标准白名单 Ingest/Retrieve 且按 (isolation_key, session_id) 幂等。"""
    examples_dir = str(Path(__file__).resolve().parent.parent / "examples")
    sys.path.insert(0, examples_dir)
    server = None
    try:
        import memory_server

        memory_server.STORE = memory_server.InMemoryStore()
        server = memory_server.ReferenceMemoryHTTPServer(("127.0.0.1", 0), memory_server.MemoryServerHandler)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        client = HttpMemoryProvider(base_url=f"http://127.0.0.1:{port}", timeout_seconds=5.0)
        sess = Session(
            session_id="s1",
            turns=[
                Turn(turn_id="t1", speaker="Caroline", content="My favorite color is green."),
                Turn(turn_id="t2", speaker="Melanie", content="Green is a calming color."),
            ],
        )
        req = IngestRequest(isolation_key="user-test-key", session=sess)
        first = client.ingest(req)
        assert first.is_success
        assert first.latency_ms is not None

        # 重复提交同一 (isolation_key, session_id) 不重复存储
        second = client.ingest(req)
        assert second.is_success
        assert second.message == "duplicate ingest ignored"

        ret_res = client.retrieve(
            RetrieveRequest(isolation_key="user-test-key", query="What color does Caroline like?")
        )
        assert ret_res.is_success
        assert ret_res.data is not None
        assert ret_res.data.formatted_memory == (
            "Caroline: My favorite color is green.\n"
            "Melanie: Green is a calming color."
        )
        assert ret_res.latency_ms is not None

        # 未写入过的隔离空间返回合法空字符串
        empty_res = client.retrieve(
            RetrieveRequest(isolation_key="other-user", query="What color?")
        )
        assert empty_res.is_success
        assert empty_res.data == RetrievePayload(formatted_memory="")
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        if sys.path and sys.path[0] == examples_dir:
            sys.path.pop(0)


def test_http_server_latency_is_not_filled_with_client_time() -> None:
    """服务端未返回 latency_ms 时保留 None，返回 0 时保留 0.0，绝不用客户端耗时填充。"""
    def missing(_url: str, _payload: dict, _timeout: float | None) -> dict:
        return {"code": 200, "message": "ok", "data": {"formatted_memory": "x"}}

    def zero(_url: str, _payload: dict, _timeout: float | None) -> dict:
        return {"code": 200, "message": "ok", "data": None, "latency_ms": 0}

    def present(_url: str, _payload: dict, _timeout: float | None) -> dict:
        return {
            "code": 200,
            "message": "ok",
            "data": {"formatted_memory": "x"},
            "latency_ms": 35,
        }

    missing_client = HttpMemoryProvider("http://memory.local", transport=missing)
    zero_client = HttpMemoryProvider("http://memory.local", transport=zero)
    present_client = HttpMemoryProvider("http://memory.local", transport=present)
    assert missing_client.retrieve(RetrieveRequest(isolation_key="iso", query="q")).latency_ms is None
    assert (
        zero_client.ingest(
            IngestRequest(
                isolation_key="iso",
                session=Session(session_id="s", turns=[Turn("t", "Alice", "hi")]),
            )
        ).latency_ms
        == 0.0
    )
    assert present_client.retrieve(RetrieveRequest(isolation_key="iso", query="q")).latency_ms == 35.0
