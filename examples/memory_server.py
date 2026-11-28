"""MemBridge 最小记忆服务参考实现 (Minimal Memory Server Example)。

注意：本脚本仅用于验证 MemBridge 标准 C/S HTTP 协议（POST /ingest 与 POST /retrieve）
的连通性、隔离空间与幂等行为。内部仅按 `isolation_key` 做全量历史字符串拼接，
**不代表真实记忆提取、压缩或向量检索算法**。

启动方式：
    python examples/memory_server.py [--port 8000]
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class InMemoryStore:
    """基于内存字典的多会话隔离存储（线程安全，按 `(isolation_key, session_id)` 幂等）。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.turns_by_key: dict[str, list[str]] = {}
        self.seen_sessions: set[tuple[str, str]] = set()

    def ingest(
        self,
        isolation_key: str,
        session_id: str,
        turns: list[dict[str, Any]],
    ) -> tuple[float, bool]:
        start = time.perf_counter()
        dedupe_key = (isolation_key, session_id)
        with self.lock:
            if dedupe_key in self.seen_sessions:
                return (time.perf_counter() - start) * 1000.0, True
            bucket = self.turns_by_key.setdefault(isolation_key, [])
            for turn in turns:
                speaker = str(turn.get("speaker") or "speaker")
                content = str(turn.get("content") or "")
                bucket.append(f"{speaker}: {content}")
            self.seen_sessions.add(dedupe_key)
        return (time.perf_counter() - start) * 1000.0, False

    def retrieve(self, isolation_key: str, query: str) -> tuple[str, float]:
        del query  # 参考实现直接拼接全部已写入轮次，不做检索筛选
        start = time.perf_counter()
        with self.lock:
            stored = list(self.turns_by_key.get(isolation_key, []))
        context = "\n".join(stored)
        return context, (time.perf_counter() - start) * 1000.0


STORE = InMemoryStore()


class ReferenceMemoryHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class MemoryServerHandler(BaseHTTPRequestHandler):
    """处理 MemBridge 标准接口协议的 HTTP Handler。"""

    def _send_json(self, status_code: int, data: dict[str, Any]) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path in ("/", "/health"):
            self._send_json(200, {"code": 200, "message": "Memory Server Ready", "data": None})
        else:
            self._send_json(404, {"code": 404, "message": "Not Found", "data": None})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError:
            self._send_json(400, {"code": 400, "message": "Invalid JSON body", "data": None})
            return

        if not isinstance(payload, dict):
            self._send_json(400, {"code": 400, "message": "JSON body must be an object", "data": None})
            return

        if self.path == "/ingest":
            isolation_key = payload.get("isolation_key")
            session = payload.get("session")
            if not isinstance(isolation_key, str) or not isolation_key.strip():
                self._send_json(400, {"code": 400, "message": "isolation_key is required", "data": None})
                return
            if not isinstance(session, dict):
                self._send_json(400, {"code": 400, "message": "session object is required", "data": None})
                return
            session_id = session.get("session_id")
            turns = session.get("turns")
            if not isinstance(session_id, str) or not session_id.strip() or not isinstance(turns, list):
                self._send_json(
                    400,
                    {"code": 400, "message": "session.session_id and session.turns are required", "data": None},
                )
                return

            latency_ms, duplicate = STORE.ingest(isolation_key.strip(), session_id.strip(), turns)
            print(
                f"[POST /ingest] key={isolation_key} session={session_id} "
                f"turns={len(turns)} duplicate={duplicate} ({latency_ms:.2f}ms)"
            )
            self._send_json(
                200,
                {
                    "code": 200,
                    "message": "duplicate ingest ignored" if duplicate else "ok",
                    "data": None,
                    "latency_ms": round(latency_ms, 3),
                },
            )

        elif self.path == "/retrieve":
            isolation_key = payload.get("isolation_key")
            query = payload.get("query")
            if not isinstance(isolation_key, str) or not isolation_key.strip():
                self._send_json(400, {"code": 400, "message": "isolation_key is required", "data": None})
                return
            if not isinstance(query, str) or not query.strip():
                self._send_json(400, {"code": 400, "message": "query is required", "data": None})
                return

            context, latency_ms = STORE.retrieve(isolation_key.strip(), query.strip())
            print(f"[POST /retrieve] key={isolation_key} query={query[:30]!r} ({latency_ms:.2f}ms)")
            self._send_json(
                200,
                {
                    "code": 200,
                    "message": "ok",
                    "data": {
                        "formatted_memory": context,
                    },
                    "latency_ms": round(latency_ms, 3),
                },
            )
        else:
            self._send_json(404, {"code": 404, "message": f"Unknown endpoint {self.path}", "data": None})

    def log_message(self, format: str, *args: Any) -> None:
        # 静默默认请求日志，只打印我们在 do_POST 中显式输出的高亮日志
        pass


def run_server(host: str = "127.0.0.1", port: int = 8000) -> None:
    server = ReferenceMemoryHTTPServer((host, port), MemoryServerHandler)
    print("=" * 72)
    print(f"MemBridge 参考记忆服务已启动: http://{host}:{port}")
    print("  说明: 仅做内存全量拼接（非真实记忆算法），用于验证 C/S 协议与幂等")
    print("  接口: POST /ingest, POST /retrieve, GET /health")
    print("  按 Ctrl+C 可随时停止服务")
    print("=" * 72)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止。")
    finally:
        server.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="MemBridge Minimal Reference Memory Server")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址 (默认 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="监听端口 (默认 8000)")
    args = parser.parse_args()
    run_server(host=args.host, port=args.port)
