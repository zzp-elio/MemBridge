"""Mem0 OSS 参考 FastAPI 服务入口。

适配 `mem0ai==2.0.4` + 独立 Qdrant Server，向 MemBridge 暴露标准 HTTP 端点：
- `POST /ingest`
- `POST /retrieve`
- `GET /health`（容器就绪检查）
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
import logging
import os
from pathlib import Path
from typing import Any

# 默认关闭 Mem0 PostHog 匿名遥测，必须在导入 `mem0` 前设置。
os.environ.setdefault("MEM0_TELEMETRY", "false")

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

try:
    from .service import Mem0BridgeService, Mem0WrapperSettings
except ImportError:  # pragma: no cover - 支持在容器 `/app` 目录内直接以 `app:app` 启动
    from service import Mem0BridgeService, Mem0WrapperSettings

logger = logging.getLogger("membridge-mem0-app")


def _default_data_dir() -> Path:
    raw = os.getenv("MEM0_DATA_DIR", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    if Path("/app").is_dir():
        return Path("/app/data")
    return Path(__file__).resolve().parent / "data"


def _parse_optional_positive_int(raw: str | None, env_name: str) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{env_name} must be a positive integer, got {raw!r}") from exc
    if value < 1:
        raise ValueError(f"{env_name} must be at least 1, got {value}")
    return value


def load_mem0_runtime_config() -> tuple[dict[str, Any], Mem0WrapperSettings]:
    """从环境变量构建 Mem0 `Memory.from_config()` 配置与 Wrapper 设置（不含明文日志）。"""
    data_dir = _default_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)

    llm_api_key = (os.getenv("OPENAI_API_KEY") or os.getenv("API_KEY") or "").strip() or None
    llm_base_url = (
        os.getenv("OPENAI_BASE_URL") or os.getenv("BASE_URL") or "https://api.openai.com/v1"
    ).strip()
    llm_model = (os.getenv("MEM0_LLM_MODEL") or os.getenv("MODEL_NAME") or "gpt-4o-mini").strip()
    llm_temperature = float(os.getenv("MEM0_LLM_TEMPERATURE", "0.1"))

    embedder_provider = (os.getenv("MEM0_EMBEDDER_PROVIDER") or "openai").strip().lower()
    embedder_model = (os.getenv("MEM0_EMBEDDER_MODEL") or "text-embedding-3-small").strip()
    embedder_dims = _parse_optional_positive_int(
        os.getenv("MEM0_EMBEDDING_DIMS"),
        "MEM0_EMBEDDING_DIMS",
    )

    qdrant_host = (os.getenv("QDRANT_HOST") or "127.0.0.1").strip()
    qdrant_port = int(os.getenv("QDRANT_PORT", "6333"))
    collection_name = (
        os.getenv("QDRANT_COLLECTION_NAME")
        or os.getenv("COLLECTION_NAME")
        or "membridge_mem0"
    ).strip()

    top_k = int(os.getenv("MEM0_TOP_K", "20"))
    threshold = float(os.getenv("MEM0_THRESHOLD", "0.1"))

    embedder_config: dict[str, Any] = {"model": embedder_model}
    if embedder_dims is not None:
        embedder_config["embedding_dims"] = embedder_dims
    if embedder_provider == "openai":
        embedder_api_key = (os.getenv("MEM0_EMBEDDER_API_KEY") or "").strip() or llm_api_key
        embedder_base_url = (os.getenv("MEM0_EMBEDDER_BASE_URL") or "").strip() or llm_base_url
        if embedder_api_key:
            embedder_config["api_key"] = embedder_api_key
        if embedder_base_url:
            embedder_config["openai_base_url"] = embedder_base_url

    vector_store_config: dict[str, Any] = {
        "host": qdrant_host,
        "port": qdrant_port,
        "collection_name": collection_name,
        "embedding_model_dims": embedder_dims if embedder_dims is not None else 1536,
    }

    llm_config: dict[str, Any] = {
        "model": llm_model,
        "temperature": llm_temperature,
        "openai_base_url": llm_base_url,
    }
    if llm_api_key:
        llm_config["api_key"] = llm_api_key

    mem0_config: dict[str, Any] = {
        "version": "v1.1",
        "llm": {
            "provider": "openai",
            "config": llm_config,
        },
        "embedder": {
            "provider": embedder_provider,
            "config": embedder_config,
        },
        "vector_store": {
            "provider": "qdrant",
            "config": vector_store_config,
        },
        "history_db_path": str(data_dir / "history.db"),
    }

    wrapper_settings = Mem0WrapperSettings(
        db_path=data_dir / "ingest_state.db",
        top_k=top_k,
        threshold=threshold,
        health_meta={
            "method": "mem0",
            "llm_model": llm_model,
            "embedder_provider": embedder_provider,
            "embedder_model": embedder_model,
            "qdrant_collection": collection_name,
        },
    )
    return mem0_config, wrapper_settings


def _initialize_mem0_service() -> Mem0BridgeService:
    from mem0 import Memory

    mem0_config, wrapper_settings = load_mem0_runtime_config()
    memory = Memory.from_config(mem0_config)
    # 预先访问一次 `entity_store`，消除 `mem0ai==2.0.4` 无锁懒加载在并发场景下的首次初始化竞态。
    _ = memory.entity_store
    logger.info(
        "Mem0 service ready (collection=%s, top_k=%d, threshold=%s)",
        wrapper_settings.health_meta.get("qdrant_collection"),
        wrapper_settings.top_k,
        wrapper_settings.threshold,
    )
    return Mem0BridgeService(memory=memory, settings=wrapper_settings)


async def _parse_json_object_body(request: Request) -> tuple[Any | None, JSONResponse | None]:
    raw = await request.body()
    if not raw:
        return {}, None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, JSONResponse(
            status_code=400,
            content={"code": 400, "message": "Invalid JSON body", "data": None, "latency_ms": 0.0},
        )
    if not isinstance(parsed, dict):
        return None, JSONResponse(
            status_code=400,
            content={"code": 400, "message": "JSON body must be an object", "data": None, "latency_ms": 0.0},
        )
    return parsed, None


def create_app(service: Mem0BridgeService | None = None) -> FastAPI:
    """创建 FastAPI 应用实例；未注入 `service` 时由 lifespan 负责初始化与清理。"""

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI):
        owns_service = service is None
        active_service = service if service is not None else _initialize_mem0_service()
        fastapi_app.state.mem0_service = active_service
        try:
            yield
        finally:
            if owns_service:
                active_service.close()

    fastapi_app = FastAPI(
        title="MemBridge Mem0 OSS Wrapper",
        description="Reference black-box HTTP wrapper around mem0ai==2.0.4 + Qdrant",
        lifespan=lifespan,
    )

    def _service(request: Request) -> Mem0BridgeService:
        svc = getattr(request.app.state, "mem0_service", None)
        if svc is None:
            raise RuntimeError("Mem0 service has not been initialized")
        return svc

    @fastapi_app.get("/health")
    def health(request: Request) -> JSONResponse:
        status, body = _service(request).handle_health()
        return JSONResponse(status_code=status, content=body)

    @fastapi_app.post("/ingest")
    async def ingest(request: Request) -> JSONResponse:
        payload, err_resp = await _parse_json_object_body(request)
        if err_resp is not None:
            return err_resp
        status, body = await run_in_threadpool(_service(request).handle_ingest, payload)
        return JSONResponse(status_code=status, content=body)

    @fastapi_app.post("/retrieve")
    async def retrieve(request: Request) -> JSONResponse:
        payload, err_resp = await _parse_json_object_body(request)
        if err_resp is not None:
            return err_resp
        status, body = await run_in_threadpool(_service(request).handle_retrieve, payload)
        return JSONResponse(status_code=status, content=body)

    return fastapi_app


app = create_app()
