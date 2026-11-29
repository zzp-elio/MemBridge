"""Mem0 OSS 参考接入核心服务逻辑（纯 Python 标准库实现）。

本模块将 MemBridge 标准 HTTP 契约 (`POST /ingest`、`POST /retrieve`、`GET /health`)
映射到 Mem0 OSS (`mem0ai==2.0.4`) 的 `Memory.add` / `Memory.search`，并负责：
1. `isolation_key` 严格校验（非空且不含空白字符）并映射为 Mem0 `user_id`；
2. 说话人角色与有效时间前置转换（具名 speaker 映射为 `user` 并保留姓名，
   标准 `user`/`assistant` 保持角色；`turn_time` 优先，其次 `session_time`）；
3. 以独立 SQLite `(isolation_key, session_id)` 成功记录表实现可重启幂等去重；
4. 在同 `isolation_key` 上串行加锁保护查表、写入与登记，不同隔离空间支持并发。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Protocol

logger = logging.getLogger("membridge-mem0-wrapper")


class Mem0MemoryProtocol(Protocol):
    """Mem0 `Memory` 最小调用约定，便于离线测试注入 Fake 实现。"""

    def add(
        self,
        messages: list[dict[str, str]],
        *,
        user_id: str | None = None,
        infer: bool = True,
    ) -> Any: ...

    def search(
        self,
        query: str,
        *,
        top_k: int = 20,
        filters: dict[str, Any] | None = None,
        threshold: float = 0.1,
    ) -> Any: ...


@dataclass(frozen=True)
class Mem0WrapperSettings:
    """Mem0 Wrapper 服务端检索与持久化参数。"""

    db_path: Path
    top_k: int = 20
    threshold: float = 0.1
    health_meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.top_k < 1:
            raise ValueError("MEM0_TOP_K must be at least 1")
        if not (0.0 <= self.threshold <= 1.0):
            raise ValueError("MEM0_THRESHOLD must be between 0.0 and 1.0")


class SQLiteSuccessStore:
    """仅保存已完成 `(isolation_key, session_id)` 的持久幂等记录表。

    注意：SQLite 成功登记与 Mem0 外部向量/历史写入之间非跨存储原子事务；
    仅在 `memory.add()` 正常返回后提交成功记录，失败时保留重放机会，但不保证无副作用。
    """

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=30.0,
        )
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ingested_sessions (
                isolation_key TEXT NOT NULL,
                session_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (isolation_key, session_id)
            )
            """
        )
        self._conn.commit()

    def contains(self, isolation_key: str, session_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                """
                SELECT 1
                FROM ingested_sessions
                WHERE isolation_key = ? AND session_id = ?
                LIMIT 1
                """,
                (isolation_key, session_id),
            )
            return cur.fetchone() is not None

    def mark_completed(self, isolation_key: str, session_id: str) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO ingested_sessions (
                        isolation_key, session_id, created_at
                    ) VALUES (?, ?, ?)
                    """,
                    (isolation_key, session_id, now_iso),
                )
                self._conn.commit()
            except Exception:
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def validate_isolation_key(raw_value: Any) -> str:
    """校验 MemBridge `isolation_key` 满足 Mem0 `user_id` 约束（非空且无空白字符）。"""
    if not isinstance(raw_value, str) or not raw_value:
        raise ValueError("isolation_key is required")
    if any(ch.isspace() for ch in raw_value):
        raise ValueError("isolation_key must not contain leading, trailing, or internal whitespace")
    return raw_value


def session_to_mem0_messages(session: Any) -> tuple[str, list[dict[str, str]]]:
    """将完整 `Session` 对象一次性转换为 Mem0 `Memory.add` 所需的有序消息列表。"""
    if not isinstance(session, Mapping):
        raise ValueError("session object is required")

    raw_session_id = session.get("session_id")
    if not isinstance(raw_session_id, str) or not raw_session_id.strip():
        raise ValueError("session.session_id must be a non-empty string")
    session_id = raw_session_id.strip()

    raw_session_time = session.get("session_time")
    if raw_session_time is not None and not isinstance(raw_session_time, str):
        raise ValueError("session.session_time must be a string or null")
    session_time = raw_session_time.strip() if isinstance(raw_session_time, str) and raw_session_time.strip() else None

    raw_turns = session.get("turns")
    if not isinstance(raw_turns, list) or not raw_turns:
        raise ValueError("session.turns must be a non-empty list")

    messages: list[dict[str, str]] = []
    for idx, raw_turn in enumerate(raw_turns):
        if not isinstance(raw_turn, Mapping):
            raise ValueError(f"session.turns[{idx}] must be an object")

        raw_speaker = raw_turn.get("speaker")
        if not isinstance(raw_speaker, str) or not raw_speaker.strip():
            raise ValueError(f"session.turns[{idx}].speaker must be a non-empty string")
        speaker = raw_speaker.strip()

        raw_content = raw_turn.get("content")
        if not isinstance(raw_content, str):
            raise ValueError(f"session.turns[{idx}].content must be a string")
        content = raw_content.strip()

        raw_turn_time = raw_turn.get("turn_time")
        if raw_turn_time is not None and not isinstance(raw_turn_time, str):
            raise ValueError(f"session.turns[{idx}].turn_time must be a string or null")

        if not content:
            continue

        turn_time = (
            raw_turn_time.strip()
            if isinstance(raw_turn_time, str) and raw_turn_time.strip()
            else None
        )
        effective_time = turn_time if turn_time is not None else session_time

        speaker_lower = speaker.lower()
        if speaker_lower in {"user", "assistant"}:
            role = speaker_lower
            rendered = content
        else:
            role = "user"
            rendered = f"{speaker}: {content}"

        if effective_time is not None:
            rendered = f"[{effective_time}] {rendered}"

        messages.append({"role": role, "content": rendered})

    if not messages:
        raise ValueError("session.turns must contain at least one non-empty message")
    return session_id, messages


def format_search_results(raw_results: Any) -> str:
    """将 Mem0 `search` 返回整理为纯文本 `formatted_memory`。

    仅读取检索结果的实际记忆文本（`memory` 或 `content`），不用记忆入库时的
    `created_at` 冒充历史事件时间；空列表合法返回空串 `""`。
    """
    if isinstance(raw_results, Mapping):
        items = raw_results.get("results", [])
    elif isinstance(raw_results, list):
        items = raw_results
    else:
        raise RuntimeError("Mem0 search() returned an unsupported payload type")

    if not isinstance(items, list):
        raise RuntimeError("Mem0 search() 'results' must be a list")

    lines: list[str] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise RuntimeError("Mem0 search() result item must be a dict")
        raw_text = item.get("memory")
        if raw_text is None or (isinstance(raw_text, str) and not raw_text.strip()):
            raw_text = item.get("content")
        if raw_text is None:
            continue
        text = str(raw_text).strip()
        if text:
            lines.append(f"- {text}")
    return "\n".join(lines)


class Mem0BridgeService:
    """面向 MemBridge C/S 协议的无状态 HTTP 分发核心 + 持久成功幂等守卫。"""

    def __init__(
        self,
        *,
        memory: Mem0MemoryProtocol,
        settings: Mem0WrapperSettings,
        store: SQLiteSuccessStore | None = None,
    ) -> None:
        self.memory = memory
        self.settings = settings
        self.store = store or SQLiteSuccessStore(settings.db_path)
        self._owns_store = store is None
        self._locks_guard = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}

    def _lock_for(self, isolation_key: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._key_locks.get(isolation_key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[isolation_key] = lock
            return lock

    def close(self) -> None:
        if self._owns_store:
            self.store.close()

    def handle_health(self) -> tuple[int, dict[str, Any]]:
        """返回容器健康探针状态与非敏感配置摘要。"""
        return 200, {
            "code": 200,
            "message": "ok",
            "data": {
                "status": "ready",
                "top_k": self.settings.top_k,
                "threshold": self.settings.threshold,
                **dict(self.settings.health_meta),
            },
            "latency_ms": 0.0,
        }

    def handle_ingest(self, payload: Any) -> tuple[int, dict[str, Any]]:
        """处理 `POST /ingest`：整 Session 一次提交 `Memory.add(infer=True)` 并登记成功记录。"""
        started = time.perf_counter()
        if not isinstance(payload, Mapping):
            return 400, {
                "code": 400,
                "message": "JSON body must be an object",
                "data": None,
                "latency_ms": _elapsed_ms(started),
            }

        try:
            isolation_key = validate_isolation_key(payload.get("isolation_key"))
            session_id, messages = session_to_mem0_messages(payload.get("session"))
        except ValueError as exc:
            return 400, {
                "code": 400,
                "message": str(exc),
                "data": None,
                "latency_ms": _elapsed_ms(started),
            }

        with self._lock_for(isolation_key):
            if self.store.contains(isolation_key, session_id):
                return 200, {
                    "code": 200,
                    "message": "already processed",
                    "data": None,
                    "latency_ms": _elapsed_ms(started),
                }

            try:
                self.memory.add(messages, user_id=isolation_key, infer=True)
            except Exception as exc:
                logger.exception(
                    "Mem0 add() failed for isolation_key=%s session_id=%s",
                    isolation_key,
                    session_id,
                )
                return 500, {
                    "code": 500,
                    "message": f"Mem0 ingest failed: {exc}",
                    "data": None,
                    "latency_ms": _elapsed_ms(started),
                }

            try:
                self.store.mark_completed(isolation_key, session_id)
            except Exception as exc:
                logger.exception(
                    "Failed to record ingest completion for isolation_key=%s session_id=%s",
                    isolation_key,
                    session_id,
                )
                return 500, {
                    "code": 500,
                    "message": f"Failed to record ingest completion: {exc}",
                    "data": None,
                    "latency_ms": _elapsed_ms(started),
                }
            return 200, {
                "code": 200,
                "message": "ok",
                "data": None,
                "latency_ms": _elapsed_ms(started),
            }

    def handle_retrieve(self, payload: Any) -> tuple[int, dict[str, Any]]:
        """处理 `POST /retrieve`：按 `isolation_key` 过滤检索并返回 `formatted_memory`。"""
        started = time.perf_counter()
        if not isinstance(payload, Mapping):
            return 400, {
                "code": 400,
                "message": "JSON body must be an object",
                "data": None,
                "latency_ms": _elapsed_ms(started),
            }

        try:
            isolation_key = validate_isolation_key(payload.get("isolation_key"))
            raw_query = payload.get("query")
            if not isinstance(raw_query, str) or not raw_query.strip():
                raise ValueError("query must be a non-empty string")
            query = raw_query.strip()
        except ValueError as exc:
            return 400, {
                "code": 400,
                "message": str(exc),
                "data": None,
                "latency_ms": _elapsed_ms(started),
            }

        with self._lock_for(isolation_key):
            try:
                raw_results = self.memory.search(
                    query,
                    filters={"user_id": isolation_key},
                    top_k=self.settings.top_k,
                    threshold=self.settings.threshold,
                )
                formatted_memory = format_search_results(raw_results)
            except Exception as exc:
                logger.exception(
                    "Mem0 search() failed for isolation_key=%s",
                    isolation_key,
                )
                return 500, {
                    "code": 500,
                    "message": f"Mem0 retrieve failed: {exc}",
                    "data": None,
                    "latency_ms": _elapsed_ms(started),
                }

        return 200, {
            "code": 200,
            "message": "ok",
            "data": {"formatted_memory": formatted_memory},
            "latency_ms": _elapsed_ms(started),
        }


def _elapsed_ms(started: float) -> float:
    return round(max(0.0, (time.perf_counter() - started) * 1000.0), 3)


__all__ = [
    "Mem0BridgeService",
    "Mem0MemoryProtocol",
    "Mem0WrapperSettings",
    "SQLiteSuccessStore",
    "format_search_results",
    "session_to_mem0_messages",
    "validate_isolation_key",
]
