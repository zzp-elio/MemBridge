# Mem0 OSS 独立参考接入（Docker + Qdrant）

本目录提供面向 **MemBridge** 标准 HTTP 契约的唯一参考记忆系统接入实现，基于锁定版本 `mem0ai==2.0.4`（`mem0ai[nlp]` + 预装 `en_core_web_sm`）与独立 `qdrant/qdrant:v1.15.3` 容器运行。

> 说明：本目录提供的离线契约测试与容器 `/health` 就绪检查不调用外部模型接口；执行写入或检索评测时，容器会向配置的 LLM 与 Embedding 端点发起真实 API 请求并产生对应调用成本，实际记忆效果取决于所选模型与数据集规模。

## 1. 目录结构

- `service.py`：纯 Python 核心服务逻辑（请求校验、角色与有效时间转换、SQLite `(isolation_key, session_id)` 成功记录表、按隔离键加锁及 Mem0 SDK 调用）。
- `app.py`：FastAPI + lifespan 入口，暴露 `POST /ingest`、`POST /retrieve` 与容器就绪探针 `GET /health`（`/health` 仅用于 Docker 健康检查，非 MemBridge 必需协议）。
- `requirements.txt`：独立锁定 `mem0ai[nlp]==2.0.4`、`fastapi` 与 `uvicorn`（不污染根仓库 `pyproject.toml`）。
- `Dockerfile`、`docker-compose.yml`、`integrations/mem0/.env.example`：单进程 Uvicorn（`--workers 1`）+ Qdrant 独立持久化部署配置。
- `test_app.py`：独立依赖环境下的 FastAPI 与 `mem0ai==2.0.4` 发行包接口验证。

## 2. 环境变量说明

复制模板创建私有 `.env`（已被 `.gitignore` 排除，切勿提交）：

```bash
cp integrations/mem0/.env.example integrations/mem0/.env
```

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `OPENAI_API_KEY` | 无（必填） | Mem0 写入阶段事实抽取使用的 OpenAI 兼容 API 密钥 |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | OpenAI 兼容网关地址 |
| `MEM0_LLM_MODEL` | `gpt-4o-mini` | Mem0 内部记忆抽取/整合模型 |
| `MEM0_LLM_TEMPERATURE` | `0.1` | Mem0 抽取温度 |
| `MEM0_EMBEDDER_PROVIDER` | `openai` | Mem0 Embedding provider；若切换为其他实现需同步确保模型/依赖可用 |
| `MEM0_EMBEDDER_MODEL` | `text-embedding-3-small` | 向量化模型名 |
| `MEM0_EMBEDDER_API_KEY` / `MEM0_EMBEDDER_BASE_URL` | 默认回退到 `OPENAI_*` | Embedding 使用独立网关时可单独指定 |
| `MEM0_EMBEDDING_DIMS` | 未显式传递时 Qdrant 默认 `1536` | 非 `1536` 维度的模型**必须显式设置**并保持与新建 Qdrant collection 一致 |
| `MEM0_TOP_K` / `MEM0_THRESHOLD` | `20` / `0.1` | 服务端内部检索深度与阈值，不通过 MemBridge 请求参数下发 |
| `MEM0_PORT` / `QDRANT_PORT` | `8002` / `6333` | 仅绑定宿主机 `127.0.0.1` 端口 |
| `QDRANT_COLLECTION_NAME` | `membridge_mem0` | Qdrant 集合名；变更嵌入维度后须更换集合名或重置卷 |
| `MEM0_TELEMETRY` | `false` | Dockerfile 与 Compose 默认关闭 PostHog 匿名遥测上报 |

> 注意：`mem0ai==2.0.4` 上游 `OpenAILLM` 在检测到环境中存在 `OPENROUTER_API_KEY` 时会自动切换至 OpenRouter；`docker-compose.yml` 仅透传上方显式声明的变量，避免宿主机无关环境变量意外劫持路由。

## 3. 启动、检查与停止

在 `integrations/mem0/` 目录下执行：

```bash
# 构建镜像并后台启动 qdrant + mem0
docker compose build
docker compose up -d

# 等待两者状态变为 healthy 并检查就绪探针
docker compose ps
curl -s http://127.0.0.1:8002/health
```

停止容器（保留持久化数据卷）：

```bash
docker compose down
```

## 4. 持久化、一致重置与 `ingest --resume` 边界

- **双存储必须协同保留或重置**：容器将数据分别持久化在 `qdrant_data`（Qdrant 向量与实体记忆）和 `mem0_data`（`/app/data/history.db` 与 Wrapper 成功记录表 `/app/data/ingest_state.db`）。**不可只清空 Qdrant 而不清空 `mem0_data`**（会导致后续重发被误判 `already processed`），也**不可只删除 `ingest_state.db` 却保留旧记忆**（可能产生重复写入）。需要彻底重置清零时，请使用同一命令同步清理两个命名卷：

```bash
docker compose down -v
```

- **显式静态恢复（`membridge ingest --resume`）边界**：SQLite 成功登记仅在 `memory.add()` 正常返回后执行，与 Qdrant 写入之间非跨存储原子事务；若某批次在 SDK 内部或进程中断时失败，不保证无部分写入副作用。仅在确认未完成批次可安全重放时，保留原记忆与成功记录并使用同一 `--run-id` 执行 `membridge ingest --resume`；若不确定状态干净，请更换新 `--run-id` 或先重置对应测试环境。
- **可观测性提示**：`mem0ai==2.0.4` 在 `infer=True` 时可能捕获部分内部 LLM 异常并输出到日志而非向外抛错；出现合法空记忆偏高时可通过 `docker compose logs mem0` 排查。

## 5. 对接 MemBridge 运行示例

在确认已于 `integrations/mem0/.env` 与根目录 `.env` 中配置好模型和密钥、且 `http://127.0.0.1:8002/health` 返回就绪状态后，可先执行固定五基准 12 题 `--smoke` 检查端到端连通性（将调用真实的提取、Embedding、答题和裁判模型）：

```bash
uv run membridge run \
  -b all \
  --smoke \
  -u http://127.0.0.1:8002 \
  --server-method mem0 \
  --server-version 2.0.4-oss \
  -w 2
```

完整单基准、分阶段（`ingest` / `ingest --resume` / `query` / `eval`）及融合报告用法请参考 [项目中文文档](../../README_zh.md)。
