"""Mem0 FastAPI HTTP 入口与 `mem0ai==2.0.4` 发行包接口契约测试（在独立依赖环境中运行）。"""

from __future__ import annotations

import inspect
from pathlib import Path
import tempfile

from fastapi.testclient import TestClient

from integrations.mem0.app import create_app
from integrations.mem0.service import Mem0BridgeService, Mem0WrapperSettings


class _StubMem0:
    def __init__(self) -> None:
        self.add_calls: list[tuple[list[dict[str, str]], str | None, bool]] = []
        self.search_calls: list[tuple[str, dict | None, int, float]] = []

    def add(self, messages, *, user_id=None, infer=True):
        self.add_calls.append((list(messages), user_id, infer))
        return {"results": [{"id": "m1", "memory": "Alice likes jasmine tea", "event": "ADD"}]}

    def search(self, query, *, top_k=20, filters=None, threshold=0.1):
        self.search_calls.append((query, filters, top_k, threshold))
        return {"results": [{"id": "m1", "memory": "Alice likes jasmine tea", "created_at": "2099-01-01"}]}


def test_mem0_sdk_2_0_4_interface_and_fastapi_routes() -> None:
    import importlib.metadata
    import os

    os.environ["MEM0_TELEMETRY"] = "false"
    import mem0
    from mem0.configs.base import MemoryConfig

    from integrations.mem0.app import load_mem0_runtime_config

    assert importlib.metadata.version("mem0ai") == "2.0.4"
    add_sig = inspect.signature(mem0.Memory.add)
    search_sig = inspect.signature(mem0.Memory.search)
    assert {"user_id", "infer"}.issubset(add_sig.parameters)
    assert {"top_k", "filters", "threshold"}.issubset(search_sig.parameters)
    assert "user_id" not in search_sig.parameters

    # 校验环境变量派生出的 Mem0 配置可通过 mem0ai==2.0.4 的 MemoryConfig Schema 验证
    runtime_cfg, wrapper_settings = load_mem0_runtime_config()
    parsed_cfg = MemoryConfig(**runtime_cfg)
    assert parsed_cfg.vector_store.provider == "qdrant"
    assert wrapper_settings.top_k >= 1

    with tempfile.TemporaryDirectory() as tmp:
        stub = _StubMem0()
        svc = Mem0BridgeService(
            memory=stub,
            settings=Mem0WrapperSettings(
                db_path=Path(tmp) / "ingest_state.db",
                top_k=15,
                threshold=0.2,
                health_meta={"method": "mem0", "version": "2.0.4"},
            ),
        )
        try:
            with TestClient(create_app(svc)) as client:
                h = client.get("/health")
                assert h.status_code == 200
                assert h.json()["data"]["top_k"] == 15

                bad = client.post("/ingest", content=b"{not json")
                assert bad.status_code == 400
                assert bad.json()["code"] == 400

                ws = client.post(
                    "/ingest",
                    json={
                        "isolation_key": "has space",
                        "session": {"session_id": "s1", "turns": [{"speaker": "user", "content": "hi"}]},
                    },
                )
                assert ws.status_code == 400

                first = client.post(
                    "/ingest",
                    json={
                        "isolation_key": "exp1_c1",
                        "session": {
                            "session_id": "s1",
                            "session_time": "2023-05-08",
                            "turns": [
                                {"turn_id": "t1", "speaker": "Caroline", "content": "I like jasmine tea", "turn_time": None},
                                {"turn_id": "t2", "speaker": "assistant", "content": "Noted", "turn_time": "2023-05-08T10:00"},
                            ],
                        },
                    },
                )
                assert first.status_code == 200
                assert first.json()["message"] == "ok"

                dup = client.post(
                    "/ingest",
                    json={
                        "isolation_key": "exp1_c1",
                        "session": {
                            "session_id": "s1",
                            "turns": [{"turn_id": "t1", "speaker": "Caroline", "content": "I like jasmine tea"}],
                        },
                    },
                )
                assert dup.status_code == 200
                assert dup.json()["message"] == "already processed"
                assert len(stub.add_calls) == 1
                assert stub.add_calls[0] == (
                    [
                        {"role": "user", "content": "[2023-05-08] Caroline: I like jasmine tea"},
                        {"role": "assistant", "content": "[2023-05-08T10:00] Noted"},
                    ],
                    "exp1_c1",
                    True,
                )

                ret = client.post(
                    "/retrieve",
                    json={"isolation_key": "exp1_c1", "query": "tea?", "question_time": None},
                )
                assert ret.status_code == 200
                assert ret.json()["data"]["formatted_memory"] == "- Alice likes jasmine tea"
                assert "2099-01-01" not in ret.json()["data"]["formatted_memory"]
                assert stub.search_calls == [("tea?", {"user_id": "exp1_c1"}, 15, 0.2)]
        finally:
            svc.close()


if __name__ == "__main__":
    test_mem0_sdk_2_0_4_interface_and_fastapi_routes()
    print("mem0 wrapper FastAPI contract test passed")
