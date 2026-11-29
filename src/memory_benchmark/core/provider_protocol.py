"""C/S 架构标准化记忆评测中间层协议 (`MemoryProvider` & `Result[T]`) 与客户端实现。

本模块定义评测框架（MemBridge）与被测记忆服务（Memory Server / Docker）之间的唯一标准契约：
1. 泛型响应封装 `Result[T]`：将协议状态码 (`code=200`)、消息 (`message`)、
   服务端自报耗时 (`latency_ms`) 与纯业务载荷 (`data: T`) 彻底解耦；
2. 极简双方法抽象接口 `MemoryProvider`：仅包含 `ingest`（按单个 `Session` 写入有序对话轮次）
   与 `retrieve`（按问题检索并返回 `RetrievePayload(formatted_memory)`），每次调用均显式传递
   `isolation_key` 由被测服务管理记忆空间隔离；
3. 标准 HTTP 请求显式白名单序列化，不透传 `metadata`、`private_metadata`、`images`、
   `normalized_role`、`top_k`、`question_id`、选项、标准答案或证据标注；
4. 幂等由 `(isolation_key, session_id)` 唯一标识，写入路径不盲目重试可能已提交的超时请求。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
import threading
import time
from typing import Any, Generic, TypeVar
import urllib.error
from urllib.parse import urlsplit
import urllib.request

from .entities import Session, Turn
from .exceptions import ConfigurationError
from .validators import validate_no_private_keys

T = TypeVar("T")
HttpTransport = Callable[[str, dict[str, Any], float | None], dict[str, Any]]
RetryCallback = Callable[[dict[str, Any]], None]
SUPPORTED_METHODS: tuple[str, ...] = ("mock", "http")


def _require_text(value: Any, field_name: str) -> None:
    """校验必填文本字段非空。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must not be blank")


def _optional_text_or_none(value: Any, field_name: str) -> None:
    """校验可选时间/文本字段为 str 或 None。"""
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or None")


@dataclass(frozen=True)
class Result(Generic[T]):
    """统一服务响应包装类。

    字段:
        code: 状态码，200 表示成功，非 200（如 400/500/502/504）表示异常。
        message: 状态描述或异常原因说明。
        data: 泛型业务数据载荷（`ingest` 为 `None`，`retrieve` 为 `RetrievePayload`）。
        latency_ms: 服务端自报的处理耗时（毫秒）。响应里缺失或为 null 时保持 None，不用客户端耗时填补。
    """

    code: int = 200
    message: str = "ok"
    data: T | None = None
    latency_ms: float | None = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.code, int) or isinstance(self.code, bool):
            raise ValueError("Result.code must be an integer")
        if self.latency_ms is not None and (
            isinstance(self.latency_ms, bool) or self.latency_ms < 0
        ):
            raise ValueError("Result.latency_ms must be a non-negative number or None")

    @property
    def is_success(self) -> bool:
        """判断本次调用是否成功 (`code == 200`)。"""
        return self.code == 200

    @classmethod
    def ok(
        cls,
        data: T | None = None,
        *,
        message: str = "ok",
        latency_ms: float | None = 0.0,
    ) -> "Result[T]":
        """快速构造成功响应 (`code=200`)。"""
        return cls(code=200, message=message, data=data, latency_ms=latency_ms)

    @classmethod
    def fail(
        cls,
        code: int = 500,
        message: str = "error",
        *,
        latency_ms: float | None = 0.0,
    ) -> "Result[T]":
        """快速构造失败响应 (`code != 200`)。"""
        if code == 200:
            raise ValueError("Failure Result code must not be 200")
        return cls(code=code, message=message, data=None, latency_ms=latency_ms)

    def to_dict(self) -> dict[str, Any]:
        """序列化为标准 JSON 字典。"""
        serialized_data: Any = self.data
        if hasattr(self.data, "to_dict") and callable(getattr(self.data, "to_dict")):
            serialized_data = self.data.to_dict()
        return {
            "code": self.code,
            "message": self.message,
            "data": serialized_data,
            "latency_ms": self.latency_ms,
        }


@dataclass(frozen=True)
class IngestRequest:
    """单次记忆写入请求：以一个 `Session`（内含 `turns: list[Turn]`）为标准传输单元。"""

    isolation_key: str
    session: Session

    def __post_init__(self) -> None:
        _require_text(self.isolation_key, "isolation_key")
        if not isinstance(self.session, Session):
            raise ValueError("session must be a Session instance")
        _require_text(self.session.session_id, "session.session_id")
        _optional_text_or_none(self.session.session_time, "session.session_time")
        for idx, turn in enumerate(self.session.turns):
            if not isinstance(turn, Turn):
                raise ValueError(f"session.turns[{idx}] must be a Turn instance")
            _require_text(turn.turn_id, f"session.turns[{idx}].turn_id")
            _require_text(turn.speaker, f"session.turns[{idx}].speaker")
            if not isinstance(turn.content, str):
                raise ValueError(f"session.turns[{idx}].content must be a string")
            _optional_text_or_none(turn.turn_time, f"session.turns[{idx}].turn_time")
        validate_no_private_keys(self.to_dict())

    @property
    def session_id(self) -> str:
        """返回当前写入会话的 session_id。"""
        return self.session.session_id

    @property
    def session_time(self) -> str | None:
        """返回当前写入会话的时间锚点。"""
        return self.session.session_time

    @property
    def turns(self) -> list[Turn]:
        """返回当前会话包含的对话轮次列表 (`list[Turn]`)。"""
        return self.session.turns

    def to_dict(self) -> dict[str, Any]:
        """按显式白名单序列化为 JSON 请求体字典（供 HTTP `POST /ingest` 发送）。"""
        return {
            "isolation_key": self.isolation_key,
            "session": {
                "session_id": self.session.session_id,
                "session_time": self.session.session_time,
                "turns": [
                    {
                        "turn_id": turn.turn_id,
                        "speaker": turn.speaker,
                        "content": turn.content,
                        "turn_time": turn.turn_time,
                    }
                    for turn in self.session.turns
                ],
            },
        }


@dataclass(frozen=True)
class RetrieveRequest:
    """单次记忆检索请求（不传 top_k、question_id、metadata、选项或标准答案）。"""

    isolation_key: str
    query: str
    question_time: str | None = None

    def __post_init__(self) -> None:
        _require_text(self.isolation_key, "isolation_key")
        _require_text(self.query, "query")
        _optional_text_or_none(self.question_time, "question_time")

    def to_dict(self) -> dict[str, Any]:
        """按显式白名单序列化为 JSON 请求体字典（供 HTTP `POST /retrieve` 发送）。"""
        return {
            "isolation_key": self.isolation_key,
            "query": self.query,
            "question_time": self.question_time,
        }


@dataclass(frozen=True)
class RetrievePayload:
    """记忆检索返回的纯业务载荷（仅包含格式化后的记忆文本）。"""

    formatted_memory: str

    def __post_init__(self) -> None:
        if not isinstance(self.formatted_memory, str):
            raise ValueError("formatted_memory must be a string")

    def to_dict(self) -> dict[str, Any]:
        return {"formatted_memory": self.formatted_memory}


class MemoryProvider(ABC):
    """极简双方法记忆评测中间层协议。

    被测记忆系统（无论是远程 HTTP Server/Docker 容器，还是本地 Mock 实现）
    均只需实现 `ingest` 与 `retrieve` 两个方法，并根据 `isolation_key` 管理记忆隔离。
    """

    @abstractmethod
    def ingest(self, request: IngestRequest) -> Result[None]:
        """将一个 Session 的对话列表写入 `request.isolation_key` 对应的记忆空间。"""
        raise NotImplementedError

    @abstractmethod
    def retrieve(self, request: RetrieveRequest) -> Result[RetrievePayload]:
        """从 `request.isolation_key` 对应的记忆空间检索相关上下文并返回 `RetrievePayload`。"""
        raise NotImplementedError


def _is_connection_refused_error(exc: BaseException) -> bool:
    """判断异常是否发生在 TCP 建连被拒阶段（请求字节尚未送达服务端，可安全重试）。"""
    if isinstance(exc, ConnectionRefusedError):
        return True
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, ConnectionRefusedError)
    return False


def _is_timeout_error(exc: BaseException) -> bool:
    """判断异常是否为超时（请求可能已进入服务端处理，非幂等写入不应盲目重试）。"""
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, TimeoutError)
    return False


def _parse_http_error_response(exc: urllib.error.HTTPError) -> dict[str, Any]:
    error_text = exc.read().decode("utf-8", errors="replace")
    try:
        parsed_err = json.loads(error_text)
        if isinstance(parsed_err, dict):
            raw_code = parsed_err.get("code")
            try:
                err_code = int(raw_code) if raw_code is not None and not isinstance(raw_code, bool) else int(exc.code)
            except (TypeError, ValueError):
                err_code = int(exc.code)
            if err_code < 400:
                err_code = int(exc.code)
            parsed_err["code"] = err_code
            parsed_err.setdefault("message", str(exc.reason))
            return parsed_err
    except json.JSONDecodeError:
        pass
    return {
        "code": int(exc.code),
        "message": f"HTTP {exc.code}: {error_text or exc.reason}",
        "data": None,
    }


def _default_urllib_transport(
    url: str,
    payload: dict[str, Any],
    timeout_seconds: float | None,
    max_retries: int = 3,
    headers: Mapping[str, str] | None = None,
    *,
    retry_on_ambiguous_result: bool = True,
    on_retry: RetryCallback | None = None,
    endpoint_label: str | None = None,
) -> dict[str, Any]:
    """使用标准库 urllib 发送 JSON POST 请求并解析 JSON 响应。

    重试策略边界：
    - 总是有限重试明确未提交的瞬态过载/建连拒绝（HTTP 429/503、ConnectionRefusedError）；
    - 仅当 `retry_on_ambiguous_result=True`（例如只读的 `/retrieve`，或显式声明幂等的 `/ingest`）
      时才重试 `502`/`504`/`TimeoutError`/其他传输异常，防止对非幂等写入造成重复入库。
    """
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_error_message = ""
    request_headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Connection": "close",
    }
    if headers:
        request_headers.update(dict(headers))

    attempts = max(1, int(max_retries))
    retryable_http_codes = (429, 502, 503, 504) if retry_on_ambiguous_result else (429, 503)
    safe_endpoint = endpoint_label or urlsplit(url).path or "/"

    def _notify_retry(attempt_index: int, wait_seconds: float, reason: str) -> None:
        if on_retry is None:
            return
        try:
            on_retry(
                {
                    "endpoint": safe_endpoint,
                    "attempt": attempt_index + 1,
                    "next_attempt": attempt_index + 2,
                    "max_attempts": attempts,
                    "wait_seconds": wait_seconds,
                    "reason": reason,
                }
            )
        except Exception:
            # 观测回调失败不得影响正常协议重试
            pass

    for attempt in range(attempts):
        req = urllib.request.Request(
            url=url,
            data=body,
            headers=request_headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
                raw_text = resp.read().decode("utf-8")
                status_code = resp.status
                break
        except urllib.error.HTTPError as exc:
            if exc.code in retryable_http_codes and attempt < attempts - 1:
                wait_seconds = 0.5 * (2**attempt)
                _notify_retry(attempt, wait_seconds, f"HTTP {exc.code}: {exc.reason}")
                time.sleep(wait_seconds)
                continue
            return _parse_http_error_response(exc)
        except (urllib.error.URLError, ConnectionError, OSError, TimeoutError) as exc:
            last_error_message = str(exc)
            is_timeout = _is_timeout_error(exc)
            can_retry = retry_on_ambiguous_result or _is_connection_refused_error(exc)
            if can_retry and attempt < attempts - 1:
                wait_seconds = 0.5 * (attempt + 1)
                _notify_retry(attempt, wait_seconds, f"{type(exc).__name__}: {last_error_message}")
                time.sleep(wait_seconds)
                continue
            error_code = 504 if is_timeout else 503
            label = "Timeout" if is_timeout else "Network error"
            return {
                "code": error_code,
                "message": f"{label} calling {url} after {attempt + 1} attempt(s): {last_error_message}",
                "data": None,
            }
    else:
        return {
            "code": 503,
            "message": f"Network error calling {url}: {last_error_message}",
            "data": None,
        }

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        return {
            "code": 502,
            "message": f"Invalid JSON response from {url}",
            "data": None,
        }

    if not isinstance(parsed, dict):
        return {
            "code": 502,
            "message": f"Expected JSON object from {url}",
            "data": None,
        }
    parsed.setdefault("code", status_code)
    return parsed


def _parse_server_latency_ms(raw_resp: Mapping[str, Any]) -> float | None:
    """只读取服务端自报的 latency_ms。缺字段或 null 保持 None，0 保留为 0.0。"""
    if "latency_ms" not in raw_resp or raw_resp.get("latency_ms") is None:
        return None
    value = raw_resp["latency_ms"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError("Protocol error: latency_ms must be a non-negative number or null")
    return float(value)


def _parse_response_code(raw_resp: Mapping[str, Any]) -> int:
    raw_code = raw_resp.get("code", 200)
    if isinstance(raw_code, bool) or not isinstance(raw_code, int):
        raise ValueError("Protocol error: response code must be an integer")
    return raw_code


class HttpMemoryProvider(MemoryProvider):
    """对接外部记忆系统 Server / Docker 容器的 HTTP 客户端中间层实现。"""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        *,
        timeout_seconds: float | None = 1800.0,
        transport: HttpTransport | None = None,
        headers: Mapping[str, str] | None = None,
        max_retries: int = 3,
        retry_ambiguous_ingest: bool = False,
        on_retry: RetryCallback | None = None,
    ) -> None:
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url must be a non-empty string")
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive or None")
        if max_retries < 1:
            raise ValueError("max_retries must be at least 1")
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.headers = dict(headers or {})
        self.max_retries = max_retries
        self.retry_ambiguous_ingest = retry_ambiguous_ingest
        self.on_retry = on_retry
        self._custom_transport = transport

    def _call_endpoint(
        self,
        endpoint: str,
        payload: dict[str, Any],
        *,
        retry_on_ambiguous_result: bool,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{endpoint}"
        if self._custom_transport is not None:
            return self._custom_transport(url, payload, self.timeout_seconds)
        return _default_urllib_transport(
            url,
            payload,
            self.timeout_seconds,
            max_retries=self.max_retries,
            headers=self.headers,
            retry_on_ambiguous_result=retry_on_ambiguous_result,
            on_retry=self.on_retry,
            endpoint_label=endpoint,
        )

    def ingest(self, request: IngestRequest) -> Result[None]:
        """调用远程 `POST /ingest` 接口写入一个 Session 的对话历史。"""
        raw_resp = self._call_endpoint(
            "/ingest",
            request.to_dict(),
            retry_on_ambiguous_result=self.retry_ambiguous_ingest,
        )
        if not isinstance(raw_resp, Mapping):
            return Result.fail(
                code=502,
                message="Protocol error: ingest response must be a JSON object",
                latency_ms=None,
            )
        try:
            code = _parse_response_code(raw_resp)
            latency_ms = _parse_server_latency_ms(raw_resp)
        except ValueError as exc:
            return Result.fail(code=502, message=str(exc), latency_ms=None)

        message = str(raw_resp.get("message") or ("ok" if code == 200 else "error"))
        if code != 200:
            return Result.fail(code=code, message=message, latency_ms=latency_ms)
        return Result.ok(None, message=message, latency_ms=latency_ms)

    def retrieve(self, request: RetrieveRequest) -> Result[RetrievePayload]:
        """调用远程 `POST /retrieve` 接口检索记忆并返回 `Result[RetrievePayload]`。"""
        raw_resp = self._call_endpoint(
            "/retrieve",
            request.to_dict(),
            retry_on_ambiguous_result=True,
        )
        if not isinstance(raw_resp, Mapping):
            return Result.fail(
                code=502,
                message="Protocol error: retrieve response must be a JSON object",
                latency_ms=None,
            )
        try:
            code = _parse_response_code(raw_resp)
            latency_ms = _parse_server_latency_ms(raw_resp)
        except ValueError as exc:
            return Result.fail(code=502, message=str(exc), latency_ms=None)

        message = str(raw_resp.get("message") or ("ok" if code == 200 else "error"))
        if code != 200:
            return Result.fail(code=code, message=message, latency_ms=latency_ms)

        data_obj = raw_resp.get("data")
        if (
            not isinstance(data_obj, Mapping)
            or "formatted_memory" not in data_obj
            or not isinstance(data_obj.get("formatted_memory"), str)
        ):
            return Result.fail(
                code=502,
                message=(
                    "Protocol error: a successful retrieve response requires "
                    "data.formatted_memory as a string. An empty string is a "
                    "valid empty retrieval; a missing or non-string field is not."
                ),
                latency_ms=latency_ms,
            )

        return Result.ok(
            RetrievePayload(formatted_memory=data_obj["formatted_memory"]),
            message=message,
            latency_ms=latency_ms,
        )


class MockMemoryProvider(MemoryProvider):
    """基于内存字典的 `MemoryProvider` 测试桩（按 `(isolation_key, session_id)` 幂等）。"""

    def __init__(
        self,
        context_by_query: Mapping[str, str] | None = None,
        default_context: str | None = None,
    ) -> None:
        self.context_by_query = dict(context_by_query or {})
        self.default_context = default_context
        self.ingested_sessions_by_key: dict[str, list[str]] = {}
        self.turns_by_key: dict[str, list[str]] = {}
        self._completed_session_keys: set[tuple[str, str]] = set()
        self._lock = threading.Lock()

    def ingest(self, request: IngestRequest) -> Result[None]:
        """将一个 Session 的全部 Turn 按 `isolation_key` 存入内存，重复 `(isolation_key, session_id)` 忽略。"""
        start = time.perf_counter()
        dedupe_key = (request.isolation_key, request.session_id)
        with self._lock:
            if dedupe_key in self._completed_session_keys:
                elapsed_ms = (time.perf_counter() - start) * 1000.0
                return Result.ok(
                    None,
                    message="duplicate ingest ignored",
                    latency_ms=elapsed_ms,
                )
            key = request.isolation_key
            self.ingested_sessions_by_key.setdefault(key, []).append(request.session_id)
            bucket = self.turns_by_key.setdefault(key, [])
            for turn in request.turns:
                bucket.append(f"{turn.speaker}: {turn.content}")
            self._completed_session_keys.add(dedupe_key)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return Result.ok(None, latency_ms=elapsed_ms)

    def retrieve(self, request: RetrieveRequest) -> Result[RetrievePayload]:
        """按 `isolation_key` 返回已写入的对话上下文并封装为 `Result[RetrievePayload]`。"""
        start = time.perf_counter()
        with self._lock:
            context = self.context_by_query.get(request.query)
            if context is None:
                if self.default_context is not None:
                    context = self.default_context
                else:
                    stored_turns = list(self.turns_by_key.get(request.isolation_key, []))
                    context = "\n".join(stored_turns)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return Result.ok(
            RetrievePayload(formatted_memory=context),
            latency_ms=elapsed_ms,
        )


def list_methods() -> tuple[str, ...]:
    """返回内置支持的 Provider 类型列表 (`mock`, `http`)。"""
    return SUPPORTED_METHODS


def create_provider(
    method_name: str = "mock",
    *,
    config: Mapping[str, Any] | None = None,
) -> MemoryProvider:
    """根据方法名与可选连接参数创建 `MemoryProvider` 实例。"""
    normalized = method_name.strip().lower()
    cfg = dict(config or {})

    if normalized == "mock" and "base_url" not in cfg:
        return MockMemoryProvider(
            context_by_query=cfg.get("context_by_query"),
            default_context=cfg.get("default_context"),
        )

    if normalized == "http" or "base_url" in cfg:
        base_url = str(cfg.get("base_url") or "http://127.0.0.1:8000")
        timeout_raw = cfg.get("timeout_seconds", 1800.0)
        timeout_seconds = float(timeout_raw) if timeout_raw is not None else None
        headers = dict(cfg.get("headers") or {})
        api_token = str(cfg.get("api_token") or "").strip()
        if api_token and "Authorization" not in headers:
            headers["Authorization"] = f"Bearer {api_token}"
        return HttpMemoryProvider(
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            headers=headers,
        )

    raise ConfigurationError(
        f"Unknown method '{method_name}'. Use 'mock' for local testing or 'http' "
        "(with base_url) to connect to a running Method Server."
    )


__all__ = [
    "HttpMemoryProvider",
    "HttpTransport",
    "IngestRequest",
    "MemoryProvider",
    "MockMemoryProvider",
    "Result",
    "RetrievePayload",
    "RetrieveRequest",
    "RetryCallback",
    "SUPPORTED_METHODS",
    "create_provider",
    "list_methods",
]
