---
id: task-007
title: Mem0 独立 Docker 部署与接入文档
status: done
depends_on: [task-006]
created: 2026-11-29
---

开始前先读 AGENTS.md 和 STATE.md。

## 为什么做

单靠 Python 源码无法让用户直接复现可隔离、可持久化的 Mem0 外部服务，上游 `memory-benchmarks/docker/mem0/` 的构建依赖也已失效且需要适配 MemBridge 环境变量与 Qdrant 服务端。需要提供最小、可复现的 `Docker + Qdrant` 容器编排及清晰的中英文接入文档，以便离线检查构建与健康启动，并为后续授权后的真实冒烟测试做好准备。

## 参考的 OSS 实现

- `third_party/methods/mem0-main/memory-benchmarks/docker-compose.yml` 与 `docker/mem0/Dockerfile`（参考 Qdrant 服务依赖、`/app/history` 卷、`uvicorn --workers 1` 与 `/health` 检查模式，同时修复其失效 `@feat/v3-pipeline` 依赖与 `MEM0_TELEMETRY=false` 缺口）。
- [docs/research/mem0-integration.md](../research/mem0-integration.md) 与 [README.md](../../README.md) / [README_zh.md](../../README_zh.md)。

## 如何做（技术实现）

1. **Docker 镜像与 Compose 编排（`integrations/mem0/`）**：
   - 编写 `integrations/mem0/Dockerfile`：固定 `mem0ai==2.0.4`、安装 `mem0ai[nlp]==2.0.4` 并在构建期预下载 `en_core_web_sm`（确保离网启动与词形还原可用）；安装 `fastapi`、`uvicorn`；默认 `ENV MEM0_TELEMETRY=false`；暴露 `8000` 端口并固定单进程 `uvicorn integrations.mem0.app:app --host 0.0.0.0 --port 8000 --workers 1`（或容器内等价模块路径 `app:app`）。
   - 编写 `integrations/mem0/docker-compose.yml` 与 `integrations/mem0/.env.example`：
     - `qdrant` 服务固定显式稳定镜像标签（例如 `qdrant/qdrant:v1.13.x`，不使用漂移的 `latest`），挂载独立持久化卷 `qdrant_data:/qdrant/storage` 并配置健康检查。
     - `mem0` 服务依赖 `qdrant` 健康就绪，挂载持久化卷 `mem0_data:/app/data`（存放 Mem0 `history.db` 与 Wrapper `ingest_state.db`），透传 `OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MEM0_LLM_MODEL`、`MEM0_EMBEDDER_PROVIDER`（默认 `openai`）、`MEM0_EMBEDDER_MODEL`、`MEM0_EMBEDDING_DIMS`、`MEM0_TOP_K`（默认 `20`）、`MEM0_THRESHOLD`（默认 `0.1`） 及对外端口 `${MEM0_PORT:-8002}:8000`。
     - 配置 `/health` Docker 健康检查，确保服务与 Qdrant 连通后再进入 ready 状态。
2. **零外部付费 API 容器构建与就绪验证**：
   - 在本地 Docker 引擎执行 `docker compose build` 验证镜像可复现构建与 `en_core_web_sm` 预装成功。
   - 在不调用真实外部付费 API 的前提下（例如注入临时 dummy key/localhost stub URL 或验证 `/health` 连通与非法请求 `400` 校验），验证 `docker compose up -d`、`qdrant` + `mem0` 健康检查变绿与 `docker compose down` 停止清理；记录是否能在本机拉取镜像及实际输出（如网络或镜像源限制须如实记录，不掩盖）。
3. **接入文档（`integrations/mem0/README.md` 与文档联动）**：
   - 编写 `integrations/mem0/README.md`，说明 Mem0 版本锚点、目录结构、环境变量表（含 `OPENROUTER_API_KEY` 覆盖陷阱提示、Embedding 维度一致性、`MEM0_TELEMETRY=false`、数据持久化与清理重置命令（Qdrant 记忆、Mem0 history 与 Wrapper 成功记录须一致保留或重置），静态 ingest --resume 的使用条件及非原子失败边界）、启动/停止步骤及对接 MemBridge CLI 的完整命令示例。
   - 说明“本地构建与容器 `/health` 就绪检查已验证，真实 LLM 记忆提取与五基准全链路运行将在授权后于 `task-008` 验证”，严禁提前在公开 README 宣称真实评测已通过。

## 要创建或修改的文件

- `integrations/mem0/Dockerfile`、`integrations/mem0/docker-compose.yml`、`integrations/mem0/.env.example`、`integrations/mem0/README.md`
- `STATE.md`、本卡

## 验收标准

- [x] `integrations/mem0/docker-compose.yml` 可脱离根仓库虚拟环境独立启动 `mem0` + `qdrant`，Qdrant 标签、Mem0 版本、密钥 env 与持久化路径明确。
- [x] `integrations/mem0/README.md` 与配置模板经人工核对无明文密钥或虚构结论，包含启动、健康检查、重置与停止命令。
- [x] 在不产生真实付费 API 调用的前提下完成 Docker 镜像构建与容器就绪验证（记录实际命令输出及任何环境限制）。
- [x] 全量离线 `uv run pytest -v`、`uv run python scripts/check_tasks.py` 与 `git diff --check` 通过。

## 不要做的事

不把真实密钥固化到镜像或提交到仓库，不提交运行时 Qdrant/SQLite 数据卷；不顺带为 MemoryOS/LightMem 等其他系统创建 Docker 部署；未经用户明确授权不执行真实付费 API 的 `/ingest` 或 `--smoke`；不将容器健康启动冒充为真实五基准端到端通过。

## 备注

- 本卡已获用户实施授权，当前为 `todo`，依赖 `task-006` 完成后认领；遵循 [决定 003](../decisions/003-mem0-and-ingest-replay.md)。
- 实施核实记录（2026-11-29）：
  - 提供独立容器配置：[Dockerfile](../../integrations/mem0/Dockerfile)（`python:3.12-slim`、`mem0ai[nlp]==2.0.4`、预装 `en_core_web_sm`、`MEM0_TELEMETRY=false`、`uvicorn app:app --workers 1`）、[docker-compose.yml](../../integrations/mem0/docker-compose.yml)（固定 `qdrant/qdrant:v1.15.3`、绑定 `127.0.0.1:8002`/`6333`、持久化卷 `qdrant_data` 与 `mem0_data`、健康检查）、[.env.example](../../integrations/mem0/.env.example) 与 [integrations/mem0/README.md](../../integrations/mem0/README.md)。
  - 在零外部付费 API 条件下完成实际构建与容器就绪验证：`docker compose build` 成功构建 `mem0-mem0`；注入占位密钥与不可达本地回环端点 `OPENAI_BASE_URL=http://127.0.0.1:9/v1` 启动 `docker compose up -d --wait`，`qdrant`（`8.4s`）与 `mem0`（`12.4s`）均变为 `healthy`；实测 `GET /health` 返回 `200`（`status=ready`），Qdrant `/collections` 已创建 `membridge_mem0` 与 `membridge_mem0_entities`，非法含空格 `isolation_key` 请求 `POST /ingest` 返回 `400`，容器内校验 `MEM0_TELEMETRY=false`、`en_core_web_sm` 离线加载正常且 `/app/data` 生成 `history.db` 与 `ingest_state.db`；验证后已执行 `docker compose down -v` 清理测试容器与卷。
  - **未验证边界**：未发起真实 LLM / Embedding API 的记忆抽取、写入或检索调用；`task-008` 真实端到端 5 基准冒烟须待独立审查与用户另行授权。
  - 审查小修（2026-11-29）：清理 [integrations/mem0/README.md](../../integrations/mem0/README.md) 面向内部开发者的流程措辞为面向普通用户的自然说明，并同步重建 `mem0-mem0` 本地 Docker 镜像。
