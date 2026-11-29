---
id: task-006
title: Mem0 OSS HTTP Wrapper 与离线契约测试
status: done
depends_on: [task-005]
created: 2026-11-29
---

开始前先读 AGENTS.md 和 STATE.md。

## 为什么做

只接入一个真实记忆系统 Mem0 OSS 作为参考实现，验证 MemBridge 的 HTTP 契约和真实评测链路。根据 [决定 003](../decisions/003-mem0-and-ingest-replay.md)，同时提供显式静态 ingest 重发恢复；不建设通用记忆系统管理平台。

## 参考的 OSS 实现

- 本地 `third_party/methods/mem0-main/`（`mem0ai==2.0.4`：`mem0/memory/main.py`、`mem0/memory/utils.py`、`mem0/memory/storage.py`、`mem0/configs/prompts.py`、`mem0/vector_stores/qdrant.py`）。
- 仓库 [docs/research/mem0-integration.md](../research/mem0-integration.md) 与 [examples/memory_server.py](../../examples/memory_server.py) 的标准 `Result` 响应格式。

## 如何做（技术实现）

1. **独立 Mem0 Wrapper**：在 `integrations/mem0/` 实现薄服务（可保留纯 Python service.py + FastAPI app.py 的简单拆分）；固定并核实 `mem0ai==2.0.4` 实际发行包接口。依赖独立于根项目；.gitignore 放行代码、测试、配置模板，排除密钥及运行数据。/health 仅用于容器检查，不是 MemBridge 必选接口。预热 entity_store 等仅在实际需要时采用，不增加通用抽象。
2. **HTTP 与数据转换**：沿用两个既有请求/响应 schema。将 isolation_key 映射为 Mem0 user_id，检索按固定版本 SDK 的 filters、top_k 等真实参数调用；检索超参为服务端配置，不由 MemBridge 下发。具名 speaker 用 role=user，姓名加在 content；标准 user/assistant 保持角色。turn_time 优先，否则 session_time，非空时在 content 加时间前缀，不另注入自定义 Prompt 或时间 metadata；检索返回记忆正文，不用 created_at 冒充对话时间。完整 Session 转换为一个消息列表，一次调用 Memory.add(infer=True)，不分块。正常 SDK 异常返回明确 HTTP/Result 错误；空记忆合法，不做 Monkey Patch，内部吞错局限在真实冒烟时检查日志。所有 latency_ms 实测。
3. **服务端简单幂等**：SQLite 表只保存成功处理的 (isolation_key, session_id)，联合主键；同隔离空间锁覆盖查表、完整 add 与提交记录。存在记录时直接返回 200、message="already processed"、data=null，不调用 SDK；add 抛错不登记成功，返回错误。跨隔离空间可并发。SQLite 与 Mem0 存储非原子，不保证失败批次无副作用；不建设 pending/sending/failed 状态、回滚、备份、事务协调或恢复接口。保持两类持久数据一致，重置需同时清理。
4. **MemBridge 显式静态 ingest --resume**：先读现有 CLI、prediction runner、manifest 与数据指纹逻辑，优先复用。必须显式提供原 --run-id，只允许未完成的独立静态 ingest；核对现有 manifest、benchmark/variant、实际数据与题目指纹（含范围、smoke 标记）、原隔离键和服务声明；省略声明继承，冲突拒绝，URL 变化提示且用户负责确认服务存储一致。拒绝完成的 ingest、已有后续阶段的目录、无法核验的目录；不覆盖既有后续实验产物。用户显式选择 --resume 即确认服务支持持久幂等、保留原状态且失败批次可安全重放；从头按序重发全部 Session，包括已完成 Conversation；服务端跳过已处理批次。沿用既有有限重试、故障隔离、非零退出与本地 Conversation 级产物记录；不新建客户端数据库、不查远端断点、不自动续跑、不全局开启歧义写入重试。恢复后仅所有 Conversation 成功才允许 query；恢复写入延迟不能当作全新入库性能。HaluMem 保持现有流式 run，不支持 resume；其他命令不新增 resume。
5. **离线验证**：Fake Memory + 实际本地 HTTP 测试验证完整 Session 一次 add、角色和时间转换、SDK 抛错及空结果、成功批次重复请求/重启后仍去重、隔离与并发。增加静态 ingest 首次部分失败、使用同一 run ID 重发、已处理 Session 不重复 add、完成后 query 的测试；验证指纹/声明冲突、已完成或后续阶段目录、HaluMem 与其他命令拒绝 resume。测试须证明真实重发路径，不仅检查 flag。保留已有五基准离线 smoke；参考 Wrapper 的真实 HTTP 入口至少做基本契约测试，独立依赖在其环境内验证，不污染根项目运行依赖。
6. **文档**：实现并验证后同步中英文 README、架构、技术指南和测试说明，说明 --resume 的显式使用条件、失败批次可能部分写入、远端状态需由接入方保证，以及恢复耗时口径。不要提前宣传未实现能力。

## 要创建或修改的文件

- `integrations/__init__.py`、`integrations/mem0/`（`__init__.py`、`service.py`、`app.py`、`requirements.txt`、`test_app.py`）、`.gitignore`
- `src/memory_benchmark/runners/prediction.py`、`src/memory_benchmark/__main__.py`
- `tests/test_mem0_integration_wrapper.py`、`tests/test_reporting_and_aggregate.py`
- `README.md`、`README_zh.md`、`docs/architecture.md`、`docs/guide/experiments-and-reporting.md`、`docs/testing.md`
- `STATE.md`、本卡

## 验收标准

- [x] Mem0 Wrapper 实现标准 ingest/retrieve，完整 Session 一次 add，speaker 与有效时间正确转换，检索不混淆创建时间；SDK 抛错明确返回，合法空结果正常。
- [x] SQLite 成功记录重启可复用，重复 Session 返回 already processed，不重复调用 SDK；隔离空间无串扰，失败不登记成功。
- [x] 显式静态 ingest --resume 按原身份重发全部 Session，成功批次由服务端跳过；恢复成功可继续 query；不兼容输入及流式恢复明确拒绝，未恢复成功不能 query。
- [x] 离线测试覆盖以上行为，现有五基准 smoke 与全部测试通过；任务一致性及 git diff --check 通过。
- [x] 公开文档描述真实使用方法和恢复边界；无未验证的付费实验声明。

## 不要做的事

不修改 third_party、真实数据、真实 .env 或无关实验产物；不增加其他记忆系统、客户端数据库、分块、Monkey Patch、远端探测、自动恢复、跨存储事务、失败回滚或流式恢复；不改变 HTTP 契约、评测语义及根项目运行依赖；不调用真实付费 API。

## 备注

- 2026-11-29：用户已批准决定 003 及本卡实施；仍为 todo，执行者认领时同步 STATE 为 doing。task-007 完成前不执行真实冒烟。
- 实施核实记录（2026-11-29）：
  - 在 `integrations/mem0/` 实现薄 HTTP Wrapper（纯 Python `service.py` + FastAPI 入口 `app.py` + `integrations/__init__.py` 包结构与 `.gitignore` 白名单），核实 PyPI `mem0ai==2.0.4` 的 `Memory.add(messages, *, user_id, infer)`、`Memory.search(query, *, top_k, filters, threshold)` 签名及 `MemoryConfig` Schema 与本地 `third_party/methods/mem0-main/` 一致；根 `pyproject.toml` 未引入任何 Mem0/FastAPI/Qdrant 运行依赖。
  - 在 `runners/prediction.py` 与 `__main__.py` 实现显式静态 `membridge ingest --resume`（同时修正 `ingest --smoke` 的 `run_mode` 写入为 `"ingest"`，抽出 `_verify_prior_ingest_identity` 共用校验并在恢复流禁用流式、已完成、非 `ingest`、下游阶段已存在及声明/指纹冲突输入）。
  - 离线验证通过：`uv run pytest -v`（70 passed、0 failed、0 skipped）、隔离环境 FastAPI 入口契约测试 `uv run --isolated --no-project --with-requirements integrations/mem0/requirements.txt --with pytest python -m pytest -v integrations/mem0/test_app.py`（1 passed、0 warnings）、`uv run python scripts/check_tasks.py` 与 `git diff --check`。真实 Docker 运行与真实付费 API 留待后续卡片验证。
  - 审查小修（2026-11-29）：将 `SQLiteSuccessStore` 改为 `PRAGMA synchronous=FULL`，为 `mark_completed()` 增加异常 `rollback()` 并在登记失败时返回 HTTP `500` 明确错误；补充对应离线回归测试，全量离线测试更新为 `71 passed`。
