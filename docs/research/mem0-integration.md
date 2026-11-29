# Mem0 OSS 接入与 Docker 部署调研记录

> 核查日期：2026-11-29 | 依据：本地 `third_party/methods/mem0-main/` 源码、`third_party/methods/MANIFEST.md`、仓库历史提交（`7fb3cd9`、`f053597`、`37d39d7`）及当前 [系统架构](../architecture.md)。

本文件为下一阶段唯一参考记忆系统（Mem0 OSS）的接入与容器化部署提供可核查的事实依据、关键约束与工程取舍，**不包含尚未执行的真实 Docker 运行或付费 API 验证结论**。

---

## 1. 上游源码核查结论

| 核查项 | 核查事实 | 源码位置 |
|---|---|---|
| 包名与版本 | `mem0ai` version `2.0.4`（License: `Apache-2.0`，Python `>=3.10,<4.0`）；与 `MANIFEST.md` 记录的 `mem0-main` product `2.0.4` 一致 | `third_party/methods/mem0-main/pyproject.toml`、`third_party/methods/MANIFEST.md` |
| 核心运行时依赖 | `qdrant-client>=1.12.0`、`pydantic>=2.7.3`、`openai>=1.90.0`、`posthog>=4.5.0`、`pytz>=2024.1`、`sqlalchemy>=2.0.31`、`protobuf>=5.29.6,<7.0.0` | `pyproject.toml:16-24` |
| 可选 NLP/检索扩展 | `[nlp]` 仅含 `spacy>=3.7.0`；`[extras]` 含 `fastembed>=0.3.1`、`sentence-transformers>=5.0.0` 等 | `pyproject.toml:27-29, 65-74` |
| 内置写入管线 | `Memory.add(..., infer=True)` 已包含 V3 分阶段批量流水线（`# === V3 PHASED BATCH PIPELINE ===`） | `mem0/memory/main.py:699-864` |
| 上游 `server/` 目录 | 完整平台型 REST 服务（Postgres + pgvector + Neo4j/Graph + Alembic + REST `/memories` & `/search`），重量级且不实现 MemBridge `/ingest` & `/retrieve` | `server/main.py`、`server/docker-compose.yaml` |
| 上游 `memory-benchmarks/` Docker | 轻量 FastAPI + Uvicorn（`--workers 1`）+ `qdrant/qdrant:latest`（port `6333`）+ `/app/history/history.db`；暴露 `/memories` & `/search`，**未实现 `/ingest`/`/retrieve`** | `memory-benchmarks/docker-compose.yml`、`memory-benchmarks/docker/mem0/Dockerfile`、`memory-benchmarks/docker/mem0/main.py` |
| 上游 benchmark Docker 两处失效点 | 1) `requirements.txt` 指向已不可取得的 `mem0ai @ git+https://github.com/mem0ai/mem0.git@feat/v3-pipeline`（`MANIFEST.md` 已注明不可直接重建）；2) `docker/mem0/main.py:233, 246` 向 `mem.search()` 传顶层 `limit=` 与 `user_id=`，而 `mem0ai==2.0.4` 的 `Memory.search()` 强制要求 `top_k=` 与 `filters={"user_id": ...}`，顶层实体参数会被 `_reject_top_level_entity_params()` 拒绝 | `memory-benchmarks/docker/mem0/requirements.txt`、`docker/mem0/main.py:233-246`、`mem0/memory/main.py:103-110, 1126-1197` |

---

## 2. 历史接入经验与重构后契约差异

仓库历史提交 `7fb3cd9`、`f053597`、`37d39d7` 曾以库内白盒适配器（`mem0_adapter.py`）接入 `mem0-main`，其发现的多项底层行为陷阱在当前 Mem0 `2.0.4` 源码中依然成立；但重构后的 MemBridge 采用黑盒 HTTP 契约（`AGENTS.md` 需求 1–2、[架构第 4.1 节](../architecture.md)）：
- 一次 `POST /ingest` 发送单个 `Session`（`isolation_key`, `session.{session_id, session_time, turns}`），**不发送基准名、题目或私有 `metadata`**。
- 一次 `POST /retrieve` 发送 `isolation_key`、`query`、`question_time`，返回 `{"code": 200, "message": "ok", "data": {"formatted_memory": "..."}, "latency_ms": ...}`。

下面逐项说明需要在外部 HTTP Wrapper 中保留或调整的行为边界：

### 2.1 `parse_messages()` 丢失非标准角色与 assistant 回声抑制陷阱
- **核实源码**：`mem0/memory/utils.py:61-70` 的 `parse_messages()` 仅拼接 `msg["role"] in {"system", "user", "assistant"}`，若直接将 LoCoMo 具名 `speaker`（如 `"Caroline"`）填入 `role`，该轮消息会被**静默丢弃**。
- **核实源码**：`mem0/configs/prompts.py:682` 的 `ADDITIVE_EXTRACTION_PROMPT` 包含 `"No Echo Extraction"`（抑制从 `assistant` 回复中重复抽取信息），而 `prompts.py:886-905`（Example 12）允许消息正文保留 `"Name: text"`。同时当未传 `agent_id` 时，`Memory._should_use_agent_memory_extraction()` 返回 `False`，`user` 与 `assistant` 共用 `ADDITIVE_EXTRACTION_PROMPT`。
- **黑盒 Wrapper 映射规则**：
  - 若 `turn.speaker.strip().lower()` 为 `"user"` 或 `"assistant"`：保留原生 `role`，正文**不**重复拼接 `"user: "` 或 `"assistant: "`；
  - 若 `turn.speaker` 为自由具名人类标识（如 `"Caroline"`、`"Melanie"`）：统一设 `role="user"`，正文前缀保留 `{speaker}: {content}`。理由：在黑盒 `/ingest` 无法获知多角色身份表时，这样无需跨 Session 持久化 `speaker->role` 状态表，且避免双人人类对话中某一方被误当作 AI assistant 回声过滤。

### 2.2 实体 ID 空白字符校验与隔离空间映射
- **核实源码**：`mem0/memory/main.py:113-141` `_validate_and_trim_entity_id()` 拒绝空串与**任何内部空白字符**（`any(c.isspace() for c in trimmed)` -> 抛出 `ValueError`）。
- **设计结论**：`POST /ingest` 与 `POST /retrieve` 将 MemBridge 的 `isolation_key` 映射为 Mem0 `user_id`（不传 `agent_id`/`run_id`，避免触发 Agent 视角 prompt）：
  - `add`: `memory.add(messages, user_id=isolation_key, metadata=..., infer=True, prompt=...)`；
  - `search`: `memory.search(query, filters={"user_id": isolation_key}, top_k=..., threshold=...)`；
  - 若入口收到空串或含空白字符的 `isolation_key`，Wrapper 先以 HTTP `400` 明确拒绝（与 `examples/memory_server.py` 风格一致），避免变成模糊 `500`。

### 2.3 对话时间戳与相对时间锚点
- **核实源码**：`mem0/memory/main.py:573-584` 的 `Memory.add()` 没有 `session_time`/`turn_time` 字段，且 `main.py:729-736` 调用 `generate_additive_extraction_prompt()` 时**未传入 `timestamp=`**，导致 `prompts.py:1007-1013` 的 `Observation Date` / `Current Date` 默认退化为容器运行当天的 UTC 日期；V3 提取也不读入 `metadata`。
- **设计结论**：
  1. 有效时间优先级遵循 MemBridge 契约：`turn.turn_time` 非空优先，否则回退 `session.session_time`，均为空则不加时间头。
  2. 为每轮构造非空时间上下文时，避免无意义重复：当各轮时间一致且已通过 Session 级时间锚点提供时或当 `turn_time` 独立变化时，统一在正文中保留简洁有效时间（例如 `[{effective_time}] {speaker_or_content}`；若正文中无独立 turn 时间且 session 有时间，同时将 `session_time` 写入 `prompt` 作为相对时间锚点：`Custom Instructions` 说明仅按该 `session_time` 解析 `"yesterday"` / `"last week"`，以及写入记忆 `metadata` 供检索返回时展示时间前缀）。
  3. 检索格式化输出：将每条返回记忆优先读取 `metadata` 中保存的对话时间或 `created_at` 拼装为可读行（如 `"- [ts] {memory}"` 或 `"- {memory}"`）；检索结果为空列表时合法返回 `formatted_memory=""`。

### 2.4 `Memory.add()` 静默吞掉 LLM 提取异常
- **核实源码**：`mem0/memory/main.py:738-748` 在 `infer=True` 时捕获 `self.llm.generate_response(...)` 的所有 `Exception`，仅记录 `logger.error(...)` 后静默返回 `[]`；同样 775-783 捕获 `embed_batch` / `embed` 异常并可能丢弃全部提取结果。
- **黑盒 Wrapper 对策**：**不修改 `third_party/`**。在 Wrapper 初始化 `Memory` 后，对 `memory.llm.generate_response`（及必要时的向量插入/embedding）包一层轻量异常观察器（使用 `threading.local` 记录最近一次提取调用的异常），一旦在 `ingest` 期间发生底层 LLM/API 异常即使 `Memory.add` 返回了 `[]`，Wrapper 仍立即返回 HTTP `502`/`500` 及标准 `Result` 错误包，确保 MemBridge 运行器、冒烟门禁能准确感知失败，不以静默 `[]` 假装成功写入。

### 2.5 并发安全、幂等持久化与写后可读性
- **核实源码**：
  - `mem0/memory/storage.py` 使用单一 `sqlite3.connect(..., check_same_thread=False)` 并带内部锁；
  - `mem0/memory/main.py:389-411` 的 `entity_store` 属性为无锁懒加载，首次并发访问存在竞态；
  - `mem0/vector_stores/qdrant.py:158-177` 仅在远程 Qdrant Server 模式（非本地文件 `path=`）下支持并发连接与 `payload_index`（本地 `QdrantClient(path=...)` 在多进程/并发下有 RocksDB/SQLite 文件锁冲突）。
- **设计结论**：
  1. **服务端进程模型**：容器内 Uvicorn 单进程（`--workers 1`），由 FastAPI 同步路由线程池响应 MemBridge 客户端 `-w > 1` 并发；启动 `lifespan` 时预先访问一次 `memory.entity_store` 消除懒加载竞态。
  2. **持久幂等去重表**：Mem0 SDK 本身不识别 MemBridge 的 `(isolation_key, session_id)`。Wrapper 在独立挂载目录（与 `history.db` 同持久化卷）维护小型 SQLite 表 `ingested_sessions(isolation_key, session_id, created_at)`（仅记录**成功完成**的批次，失败不落盘以允许显式重试），并在 `isolation_key` 维度加锁防止同对话并发重入；重复到达的已成功批次直接返回 `code=200, message="duplicate ingest ignored"`，不重复调用 LLM。
  3. **写后立即可检索**：`Memory.add()` 为同步写入（Phase 6 完成 Qdrant `upsert` 与 SQLite `history` 后才返回），与 MemBridge 写入确认语义一致。
  4. **单 Session 批粒度控制**：默认将单个 `POST /ingest` 的 `session.turns` 按可配置块大小（环境变量 `MEM0_INGEST_CHUNK_SIZE`，默认整 Session 或适中上限如 `20` 轮分块顺序 `add()`）写入，既避免超长 Session 撑爆提取 LLM 上下文，又对外部保持单一 Session 请求契约；若某块 LLM 异常即失败返回，不将 `session_id` 写入幂等完成表。

---

## 3. 架构、依赖隔离与部署关键决策

### 3.1 独立目录与零依赖污染
- Mem0 HTTP Wrapper 与容器编排放在仓库顶层独立目录 `integrations/mem0/`（`.gitignore` 白名单同步放行代码与配置模板，排除 `.env` 与本地运行时数据卷）。
- `mem0ai`、`fastapi`、`uvicorn`、`qdrant-client` **绝不**加入根目录 `pyproject.toml`；MemBridge 评测核心只通过 HTTP 与之交互。

### 3.2 服务框架与可测试性取舍
- **生产/Docker 运行**：推荐 `FastAPI` + `uvicorn --workers 1`，对齐上游 `memory-benchmarks/docker/mem0/` 惯例，具备 `lifespan` 预热、`/health` 就绪探测与标准 Threadpool 并发。
- **离线单元测试**：将所有 Mem0 语义适配逻辑（参数校验、SQLite 幂等状态、角色与时间戳映射、LLM 异常传播、检索格式化、per-`isolation_key` 锁）下沉到纯 Python `service.py`（仅依赖标准库 + 鸭子类型 `Memory` 接口）。这样根目录 `uv run pytest` 无需安装 `mem0ai` 或 `fastapi` 即可全量验证业务契约与与 `MemBridge` CLI 的 HTTP Socket 端到端链路；FastAPI 真实启动与 Qdrant 联调则在独立 Docker 构建/启动验收（`task-007`）验证。

### 3.3 Qdrant、Embedder 与 Telemetry 配置取舍
- **向量库模式**：采用独立 `qdrant/qdrant` 容器（固定具体稳定 tag，不用飘移的 `:latest`）+ 持久化挂载卷，而非容器内本地文件模式 `QdrantClient(path=...)`；原因：远程 Server 模式支持过滤索引 `payload_index`（`user_id` keyword 索引）且避免本地文件锁争用。
- **Embedder 选项**：
  - 默认采用 OpenAI-compatible Embedder（`MEM0_EMBEDDER_PROVIDER=openai`，默认 `text-embedding-3-small`，支持 `OPENAI_BASE_URL` / `OPENAI_API_KEY`）：镜像体积小（免除 PyTorch/SentenceTransformers 体积与模型下载不确定性），且与用户 OpenAI 兼容环境一致；若配置 `MEM0_EMBEDDING_DIMS`，则同时传入 `embedder.config.embedding_dims` 与 `vector_store.config.embedding_model_dims` 确保集合维度一致（未显式设置时按 `mem0/embeddings/openai.py:18-19` 不向兼容 API 发送 `dimensions` 参数，避免非 OpenAI 后端报错，collection 维度使用对应模型默认值如 `1536`）。
  - 可选本地 HuggingFace 路径仅作为配置说明保留，不作为默认轻量镜像构建依赖。
- **spaCy 与 BM25 可选性**：在 `integrations/mem0/Dockerfile` 安装 `mem0ai==2.0.4` 及 `[nlp]` 并构建期预下载 `en_core_web_sm`（避免首次运行时向公网下载模型，`mem0/utils/spacy_models.py:30-42`）；`fastembed`（Qdrant `"bm25"` 稀疏向量编码）会在首次 `add` 时拉取 `Qdrant/bm25`，由于 `mem0/vector_stores/qdrant.py:95-100` 在未安装 `fastembed` 时优雅降级为纯稠密向量检索，默认轻量镜像不强绑 `fastembed` 运行时下载（并在文档说明如需启用稀疏 BM25 的安装方式）。
- **Telemetry 禁用与环境陷阱**：Dockerfile 与 `docker-compose.yml` 默认设置 `MEM0_TELEMETRY=false` 禁用 PostHog 上报（`mem0/memory/telemetry.py:14-19`）；注意上游 `mem0/llms/openai.py:41` 只要检测到环境变量存在 `OPENROUTER_API_KEY` 就会强切到 OpenRouter，文档与 compose 环境透传需明确只透传用户显式选择的 LLM/Embedder 配置。
- **内置检索超参**：`MEM0_TOP_K`（默认 `20`）与 `MEM0_THRESHOLD`（默认 `0.1`）全部作为服务端自身配置，绝不通过 MemBridge `/retrieve` 请求体下发（遵守协议白名单约束）。

---

## 4. 尚未验证范围

以下内容属于 `task-006` 至 `task-008` 待实施与待授权验证项，当前均**未运行**：
1. `integrations/mem0/` 具体代码实现及本地 loopback HTTP 契约测试；
2. `docker compose build` 与 `Mem0 + Qdrant` 容器真实健康启动；
3. 真实付费 LLM / Embedding API 驱动下的五基准 12 题端到端 `--smoke` 运行。
