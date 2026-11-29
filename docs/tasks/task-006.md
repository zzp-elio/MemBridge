---
id: task-006
title: Mem0 OSS HTTP Wrapper 与离线契约测试
status: todo
depends_on: [task-005]
created: 2026-11-29
---

开始前先读 AGENTS.md 和 STATE.md。

## 为什么做

MemBridge 重构后仅保留标准黑盒 HTTP 契约（`POST /ingest`、`POST /retrieve`、`GET /health`），且用户已明确只接入 Mem0 开源版作为唯一真实参考记忆系统。调研（[docs/research/mem0-integration.md](../research/mem0-integration.md)）发现上游 `memory-benchmarks/docker/mem0/` 不仅未实现 MemBridge 接口，其依赖也已失效且搜索调用与 `mem0ai==2.0.4` 签名不兼容，同时存在非标准 `speaker` 丢失、无对话时间戳字段、LLM 异常被静默吞掉、无 `(isolation_key, session_id)` 幂等及 `entity_store` 并发竞态等问题。因此需要在 `integrations/mem0/` 实现薄 HTTP Wrapper 并先用零外部 API 的离线测试锁死行为边界。

## 参考的 OSS 实现

- 本地 `third_party/methods/mem0-main/`（`mem0ai==2.0.4`：`mem0/memory/main.py`、`mem0/memory/utils.py`、`mem0/memory/storage.py`、`mem0/configs/prompts.py`、`mem0/vector_stores/qdrant.py`）。
- 仓库 [docs/research/mem0-integration.md](../research/mem0-integration.md) 与 [examples/memory_server.py](../../examples/memory_server.py) 的标准 `Result` 响应格式。

## 如何做（技术实现）

1. **核心服务抽象与依赖隔离（`integrations/mem0/`）**：
   - 将所有 MemBridge ↔ Mem0 SDK 转换逻辑放在纯 Python 模块 `integrations/mem0/service.py`（仅依赖标准库与鸭子类型 `Memory` 对象）；Web 入口 `integrations/mem0/app.py` 封装 FastAPI + 生命周期预热（`memory.entity_store`），并在需要时支持通过隔离环境运行。
   - 不得向根目录 `pyproject.toml` 添加 `mem0ai`、`fastapi`、`uvicorn` 或 `qdrant-client`；仅用 `integrations/mem0/requirements.txt` 固定依赖（含 `mem0ai==2.0.4`），并在 `.gitignore` 放行 `!integrations/` 与 `!integrations/mem0/**`（同时排除 `.env`、SQLite 状态文件与本地存储目录）。
2. **严格 HTTP 契约与错误传播**：
   - `GET /health` 返回就绪状态与非敏感配置摘要（LLM/Embedder provider/model、top_k、collection）。
   - `POST /ingest` 校验 `isolation_key`（非空且不含内部空白字符，符合 Mem0 `_validate_and_trim_entity_id` 限制；不合法直接返回 HTTP `400`）及 `session.{session_id, turns}`。
   - `POST /retrieve` 校验 `isolation_key` 与非空 `query`，调用 `memory.search(query, filters={"user_id": isolation_key}, top_k=..., threshold=...)`；合法空结果返回 `formatted_memory=""`，否则返回逐条可读文本；`latency_ms` 均在服务端实测。
   - 严禁配置 `infer=False` 冒充真实记忆提取，严禁透传/伪造 LLM token 与内部计算成本。
3. **语义保真、幂等与并发安全**：
   - Speaker/Role 映射：`"user"`/`"assistant"` 保持原角色且不重复前缀；具名人类 speaker（如 `"Caroline"`）映射 `role="user"` 并在 `content` 前置 `{speaker}: `。
   - 时间戳处理：按 `turn_time` 优先于 `session_time` 计算有效时间并写入正文/记忆 metadata；非空 `session_time` 同时通过 `Memory.add(..., prompt=...)` 传入相对时间锚点，避免退化为容器当前日期。
   - 超长 Session 分块：支持环境变量 `MEM0_INGEST_CHUNK_SIZE`（正整数，或合理默认值）按序分块调用 `memory.add()`，保持对外单一 Session 原子成功语义。
   - 失败显式暴露：通过包裹 `memory.llm.generate_response`（不改动 `third_party/`）拦截 `Memory.add()` 内部静默吞掉的 LLM 异常并直接返回 HTTP `502`/`500` 错误。
   - 持久幂等与并发锁：使用本地 SQLite（WAL/文件持久化于配置数据目录）持久化已成功 `(isolation_key, session_id)` 记录；仅在全部块成功写入后提交幂等记录，重复提交返回 `code=200, message="duplicate ingest ignored"`；同 `isolation_key` 写入加锁，跨 `isolation_key` 允许并发执行。
4. **零外部 API 离线测试**：
   - 新增独立测试模块（`tests/test_mem0_integration_wrapper.py`），使用内存或 Fake `Memory` Stub + 本地 loopback HTTP 验证：`/ingest` 与 `/retrieve` 契约、空白 `isolation_key` 400 拒绝、speaker 与 `turn_time`/`session_time` 优先级、`Memory.add` 吞错被准确拦截成 HTTP 5xx、SQLite 重建实例后 `(isolation_key, session_id)` 仍幂等去重、多 `isolation_key` 隔离与并发写入无串扰、以及经 `MemBridge` CLI（`run -b all --smoke -u ...` + Fake OpenAI Stub）跑通 12 题离线链路。

## 要创建或修改的文件

- `integrations/mem0/__init__.py`、`integrations/mem0/service.py`、`integrations/mem0/app.py`、`integrations/mem0/requirements.txt`
- `.gitignore`（放行 `integrations/mem0/` 代码与配置模板，排除运行时数据与 `.env`）
- `tests/test_mem0_integration_wrapper.py`
- `docs/testing.md`（追加新测试模块索引一行）
- `STATE.md`、本卡

## 验收标准

- [ ] `integrations/mem0/` 完整实现 `/ingest`、`/retrieve`、`/health`，`pyproject.toml` 核心依赖保持纯净。
- [ ] `parse_messages` 角色/说话人、有效时间优先级、LLM 失败传播、SQLite 重启幂等与 `isolation_key` 隔离均通过单元测试证明，无真实 API 调用。
- [ ] 根目录 `uv run pytest -v` 通过本地 Fake `Memory` + loopback HTTP 完整跑通 `membridge run -b all --smoke`。
- [ ] `uv run python scripts/check_tasks.py` 与 `git diff --check` 通过。

## 不要做的事

不修改 `third_party/`、`data/` 或 `.env`；不向根目录 `pyproject.toml` 引入 Mem0/FastAPI/Qdrant 运行依赖；不新增多系统通用 Adapter 抽象或插件平台；不执行 Docker 容器外真实付费 API 评测；仅当本卡已被认领实施时才将状态改为 `doing`。

## 备注

- 本卡当前为 `todo` 规划态，待用户审阅实施方案并批准后方可认领执行。
