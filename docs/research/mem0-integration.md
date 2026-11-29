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

以下为源码调研及经 [决定 003](../decisions/003-mem0-and-ingest-replay.md) 确认的最小接入方案。

### 2.1 `parse_messages()` 丢失非标准角色与 assistant 回声抑制陷阱
- **核实源码**：`mem0/memory/utils.py:61-70` 的 `parse_messages()` 仅拼接 `msg["role"] in {"system", "user", "assistant"}`，若直接将 LoCoMo 具名 `speaker`（如 `"Caroline"`）填入 `role`，该轮消息会被**静默丢弃**。
- **核实源码**：`mem0/configs/prompts.py:682` 的 `ADDITIVE_EXTRACTION_PROMPT` 包含 `"No Echo Extraction"`（抑制从 `assistant` 回复中重复抽取信息），而 `prompts.py:886-905`（Example 12）允许消息正文保留 `"Name: text"`。同时当未传 `agent_id` 时，`Memory._should_use_agent_memory_extraction()` 返回 `False`，`user` 与 `assistant` 共用 `ADDITIVE_EXTRACTION_PROMPT`。
- **黑盒 Wrapper 映射规则**：
  - 若 `turn.speaker.strip().lower()` 为 `"user"` 或 `"assistant"`：保留原生 `role`，正文**不**重复拼接 `"user: "` 或 `"assistant: "`；
  - 若 `turn.speaker` 为自由具名人类标识（如 `"Caroline"`、`"Melanie"`）：统一设 `role="user"`，正文前缀保留 `{speaker}: {content}`。理由：在黑盒 `/ingest` 无法获知多角色身份表时，这样无需跨 Session 持久化 `speaker->role` 状态表，且避免双人人类对话中某一方被误当作 AI assistant 回声过滤。

### 2.2 实体 ID 空白字符校验与隔离空间映射
- **核实源码**：`mem0/memory/main.py:113-141` `_validate_and_trim_entity_id()` 拒绝空串与**任何内部空白字符**（`any(c.isspace() for c in trimmed)` -> 抛出 `ValueError`）。
- **设计结论**：`POST /ingest` 与 `POST /retrieve` 将 MemBridge 的 `isolation_key` 映射为 Mem0 `user_id`（不传 `agent_id`/`run_id`，避免触发 Agent 视角 prompt）：
  - `add`: `memory.add(messages, user_id=isolation_key, infer=True)`；
  - `search`: `memory.search(query, filters={"user_id": isolation_key}, top_k=..., threshold=...)`；
  - 若入口收到空串或含空白字符的 `isolation_key`，Wrapper 先以 HTTP `400` 明确拒绝（与 `examples/memory_server.py` 风格一致），避免变成模糊 `500`。

### 2.3 对话时间戳与相对时间锚点
- **核实源码**：`mem0/memory/main.py:573-584` 的 `Memory.add()` 没有 `session_time`/`turn_time` 字段，且 `main.py:729-736` 调用 `generate_additive_extraction_prompt()` 时**未传入 `timestamp=`**，导致 `prompts.py:1007-1013` 的 `Observation Date` / `Current Date` 默认退化为容器运行当天的 UTC 日期；V3 提取也不读入 `metadata`。
- **接入取舍**：每轮有效时间取 turn_time，缺失时取 session_time，非空时间直接作为 content 前缀，例如 `[2023-05-10] Caroline: I went to Beijing yesterday.`。不额外修改提取 Prompt 或依赖时间 metadata；这保留原始时间信息，但不保证 Mem0 正确理解相对日期。检索仅格式化实际记忆正文，不能将 created_at 当作对话时间。空检索结果返回 formatted_memory=""。


### 2.4 `Memory.add()` 静默吞掉 LLM 提取异常
- **核实源码**：`mem0/memory/main.py:738-748` 在 `infer=True` 时捕获 `self.llm.generate_response(...)` 的所有 `Exception`，仅记录 `logger.error(...)` 后静默返回 `[]`；同样 775-783 捕获 `embed_batch` / `embed` 异常并可能丢弃全部提取结果。
- **接入取舍**：正常传播 SDK 抛出的异常，不替换内部方法或监控每个子组件。合法空结果不是错误；真实冒烟检查 Mem0 日志中被 SDK 捕获的异常，并如实记录此可观测性限制。


### 2.5 并发安全、幂等持久化与写后可读性
- **核实源码**：
  - `mem0/memory/storage.py` 使用单一 `sqlite3.connect(..., check_same_thread=False)` 并带内部锁；
  - `mem0/memory/main.py:389-411` 的 `entity_store` 属性为无锁懒加载，首次并发访问存在竞态；
  - `mem0/vector_stores/qdrant.py:158-177` 仅在远程 Qdrant Server 模式（非本地文件 `path=`）下支持并发连接与 `payload_index`（本地 `QdrantClient(path=...)` 在多进程/并发下有 RocksDB/SQLite 文件锁冲突）。
- **设计结论**：
  1. **服务端进程模型**：容器内 Uvicorn 单进程（`--workers 1`），由 FastAPI 同步路由线程池响应 MemBridge 客户端 `-w > 1` 并发；启动 `lifespan` 时预先访问一次 `memory.entity_store` 消除懒加载竞态。
  2. **持久成功记录**：独立 SQLite 联合主键 (isolation_key, session_id)，仅保存成功完成的批次。同空间简单锁保护查表、add 和登记；成功登记后响应 200，重复批次响应 message="already processed"、data=null，不调用 SDK。SDK 写入与登记非原子，未登记不保证无副作用；不实现事务回滚、失败状态机或自动清理。
  3. **写后可读**：同步调用 Memory.add() 后登记成功记录。正常处理与 SDK 抛错按现有接口语义返回，内部吞错的限制见上节。
  4. **Session 粒度**：整个 Session 转换后一次调用 Memory.add(infer=True)，不在 Wrapper 内分块。Mem0 的内部处理属于其自身实现。
  5. **静态重发恢复**：由用户显式使用 MemBridge ingest --resume，按原 Run ID 和数据身份从头重发，服务端按成功记录去重。仅未完成静态独立 ingest；HaluMem 不支持。记忆和成功记录须保持一致，失败批次不确定能否安全重放时使用新 Run ID 或由服务端恢复干净状态。详见决定 003。


---

## 3. 架构、依赖隔离与部署关键决策

### 3.1 独立目录与零依赖污染
- Mem0 HTTP Wrapper 与容器编排放在仓库顶层独立目录 `integrations/mem0/`（`.gitignore` 白名单同步放行代码与配置模板，排除 `.env` 与本地运行时数据卷）。
- `mem0ai`、`fastapi`、`uvicorn`、`qdrant-client` **绝不**加入根目录 `pyproject.toml`；MemBridge 评测核心只通过 HTTP 与之交互。

### 3.2 服务框架与可测试性取舍
- **生产/Docker 运行**：推荐 `FastAPI` + `uvicorn --workers 1`，对齐上游 `memory-benchmarks/docker/mem0/` 惯例，按实际需要使用 `lifespan` 预热、`/health` 就绪探测与标准 Threadpool 并发。
- **离线单元测试**：将所有 Mem0 语义适配逻辑（参数校验、SQLite 成功记录、角色与时间戳映射、SDK 异常传播、检索格式化、per-`isolation_key` 锁）下沉到纯 Python `service.py`（仅依赖标准库 + 鸭子类型 `Memory` 接口）。这样根目录 `uv run pytest` 无需安装 `mem0ai` 或 `fastapi` 即可全量验证业务契约与与 `MemBridge` CLI 的 HTTP Socket 端到端链路；FastAPI 真实启动与 Qdrant 联调则在独立 Docker 构建/启动验收（`task-007`）验证。

### 3.3 Qdrant、Embedder 与 Telemetry 配置取舍
- **向量库模式**：采用独立 `qdrant/qdrant` 容器（固定具体稳定 tag，不用飘移的 `:latest`）+ 持久化挂载卷，而非容器内本地文件模式 `QdrantClient(path=...)`；原因：远程 Server 模式支持过滤索引 `payload_index`（`user_id` keyword 索引）且避免本地文件锁争用。
- **Embedder 选项**：
  - 默认采用 OpenAI-compatible Embedder（`MEM0_EMBEDDER_PROVIDER=openai`，默认 `text-embedding-3-small`，支持 `OPENAI_BASE_URL` / `OPENAI_API_KEY`）：镜像体积小（免除 PyTorch/SentenceTransformers 体积与模型下载不确定性），且与用户 OpenAI 兼容环境一致；若配置 `MEM0_EMBEDDING_DIMS`，则同时传入 `embedder.config.embedding_dims` 与 `vector_store.config.embedding_model_dims` 确保集合维度一致（未显式设置时按 `mem0/embeddings/openai.py:18-19` 不向兼容 API 发送 `dimensions` 参数，避免非 OpenAI 后端报错，collection 维度使用对应模型默认值如 `1536`）。
  - 可选本地 HuggingFace 路径仅作为配置说明保留，不作为默认轻量镜像构建依赖。
- **spaCy 与 BM25 可选性**：在 `integrations/mem0/Dockerfile` 安装 `mem0ai==2.0.4` 及 `[nlp]` 并构建期预下载 `en_core_web_sm`（避免首次运行时向公网下载模型，`mem0/utils/spacy_models.py:30-42`）；`fastembed`（Qdrant `"bm25"` 稀疏向量编码）会在首次 `add` 时拉取 `Qdrant/bm25`，由于 `mem0/vector_stores/qdrant.py:95-100` 在未安装 `fastembed` 时优雅降级为纯稠密向量检索，默认轻量镜像不强绑 `fastembed` 运行时下载（并在文档说明如需启用稀疏 BM25 的安装方式）。
- **Telemetry 禁用与环境陷阱**：Dockerfile 与 `docker-compose.yml` 默认设置 `MEM0_TELEMETRY=false` 禁用 PostHog 上报（`mem0/memory/telemetry.py:14-19`）；注意上游 `mem0/llms/openai.py:41` 只要检测到环境变量存在 `OPENROUTER_API_KEY` 就会强切到 OpenRouter，文档与 compose 环境透传需明确只透传用户显式选择的 LLM/Embedder 配置。
- **内置检索超参**：`MEM0_TOP_K`（默认 `20`）与 `MEM0_THRESHOLD`（默认 `0.1`）全部作为服务端自身配置，绝不通过 MemBridge `/retrieve` 请求体下发（遵守协议白名单约束）。

---

## 4. 验证记录与未验证边界

### 已完成验证

1. **离线契约与恢复回归**：覆盖 [service.py](../../integrations/mem0/service.py)（`synchronous=FULL`、写入/提交回滚与 HTTP `500`、SQLite 重启幂等、`400` 空白键校验、说话人与有效时间转换、跨空间并发写及静态 `ingest --resume`），以及独立隔离环境下 [test_app.py](../../integrations/mem0/test_app.py) 对 `mem0ai==2.0.4` 发行包接口与 `MemoryConfig` Schema 的检验。
2. **Docker 构建与无付费 API 就绪验证**：构建 [Dockerfile](../../integrations/mem0/Dockerfile)（`mem0ai[nlp]==2.0.4` + 预装 `en_core_web_sm` + `MEM0_TELEMETRY=false` + `uvicorn --workers 1`），配合 `qdrant/qdrant:v1.15.3` 启动通过 `/health` 与持久化 SQLite 初始化校验。
3. **授权真实五基准 12 题 `--smoke` 摘要（2026-11-29，脱敏）**：
   - 运行标识：`smoke_mem0_v204_20261129`（CLI 命令：`uv run membridge run -b all --smoke -u http://127.0.0.1:8002 --server-method mem0 --server-version 2.0.4-oss -w 2`），退出码 `0`，总耗时 `2m35.50s`（155.50s）。
   - 实际模型与配置：`MEM0_LLM_MODEL=gpt-4o-mini`、`Answer/Judge LLM=gpt-4o-mini`、`MEM0_EMBEDDER_PROVIDER=openai`、`MEM0_EMBEDDER_MODEL=text-embedding-3-small`（`1536` 维）、`MEM0_TOP_K=20`、`MEM0_THRESHOLD=0.1`、`w=2` 并发。
   - 链路与存储核查：容器日志共 70 行（仅含 1 条 `qdrant_client 1.20.0` vs 服务端 `1.15.3` 小版本提示 warning，无 `ERROR` / `Exception` 或 SDK 吞错记录）；Qdrant 生成 `15` 条主记忆点（`membridge_mem0`）与 `30` 条实体点（`membridge_mem0_entities`），`/app/data/ingest_state.db` 准确落盘 `14` 条成功 Session 记录，`/app/data/history.db` 含 `15` 条历史记录；全部产物经脚本检查无 `.env` 密钥泄露。
   - 协议与统计核查：五基准 12 题完成率与评分覆盖率均为 `100%`（`judge_error_count=0`、`undecidable_count=0`、`missing_prediction_count=0`），`formal_eligible=false`、`provisional=true`。Answer LLM 实测合计 `2,369` tokens（`2,216` prompt + `153` completion）；各基准服务端平均写入耗时 `5,164.9–10,080.3 ms/session`、检索耗时 `539.1–1,434.8 ms/query`、返回记忆平均长度 `15.6–40.0 tokens`；HaluMem 严格按 `s1 -> q1`（`10 tokens`）再 `s2 -> q1`（`30 tokens`）交错隔离；BEAM `event_ordering` 同时保存逐条 rubric 均值与独立 `event_ordering_metrics`（含 `f1`/`tau_norm`）。
   - 观察到的行为限制：`smoke_locomo_b` 原生冒烟样本提供了 `session_1_date_time = "10:00 am on 3 June, 2023"`（实际运行目录 `outputs/smoke_mem0_v204_20261129__locomo/` 中的 `manifest.json` 通过 `dataset_sha256` 指向随包 `smoke` fixture，`answer_prompts.prediction.jsonl` 保存了最终检索输出 `"- Bob moved to Seattle on November 28, 2026 to start a new engineering job."`；该真实运行未留存发往 Mem0 的原始 HTTP ingest 请求报文，离线链路复现已证实 `LoCoMoAdapter -> HttpMemoryProvider -> Mem0BridgeService` 确将 `session_time = "10:00 am on 3 June, 2023"` 传入 `/ingest` 并拼入正文前缀 `[10:00 am on 3 June, 2023] Bob: ...`）。因第 2.3 节所述 Mem0 `2.0.4` SDK 在 `Memory.add()` 调用抽取模板时未传递 `timestamp=`、头部仍以容器运行当日 UTC 日期（`2026-11-29`）作为基准，对话中的 `"yesterday"` 仍在 `smoke_locomo_b` 中被提取模型解析为 `"November 28, 2026"`（保留为黑盒 Mem0 时间理解局限，未改动 Mem0 提示词或算法）；12 题诊断分值（合成微平均 `0.7917`）仅体现链路正常与提取/检索真实运作，不代表全量数据集效果。

### 未验证范围

- 全量 9,307 道原生题目 / 5,776 道融合题目的正式评测与真实 API 成本；
- 其他记忆系统（如 MemoryOS、LightMem、SimpleMem、A-Mem 等）在本框架下的接入与跨系统对比实验。
