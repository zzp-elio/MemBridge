---
id: task-001
title: 基线核对、开发规范与协议精简
status: done
depends_on: []
created: 2026-11-28
---

开始前先读 AGENTS.md 和 STATE.md。

## 为什么做

先验证本地工作树和离线测试基线；当前 Provider 直接序列化内部 Session，泄露无关元数据，且 top_k、question_id 等限制/暴露信息。Coordinator 不再符合 CLI 定位。

## 参考的 OSS 实现

PalBot `849c49d` 的 AGENTS.md、STATE.md、docs/tasks/task-105.md 提供任务治理参考；MemBridge `74331c4` 的 core/provider_protocol.py、core/entities.py、examples/memory_server.py 是实际改造基线。AML 的公开 README 仅用于 Add/Search 黑盒边界对照，不直接复制实现。

## 如何做（技术实现）

核对 git status、实际 HEAD、依赖与现有测试。落实决定 001 的 HTTP 字段白名单、幂等和空记忆语义；保留 speaker 原名和时间；删除 Coordinator 及相应测试、公开导出和文档，删除 top_k 全链路及不必要兼容入口；更新示例服务及 mock 测试行为（不依靠真实题号）。明确示例服务仅作参考，不假装真实记忆算法。检查现有外部适配脚本是否依赖 is_last_session；有实质兼容风险时记录并反馈。

详细业务约束见 [决定 001](../decisions/001-refactor-contract.md)。

## 要创建或修改的文件

core/provider_protocol.py、core/entities.py、runners/prediction.py、__main__.py、coordinator/、examples/memory_server.py、相关 tests 与 README；本卡、STATE、协议决定及必要调研。目录调整以实际需求为准。

## 验收标准

- [x] 严格校验两个请求的实际 JSON 字段，不透传答案、metadata 或题号；具名 speaker 与时间不丢失。
- [x] 空字符串成功、缺失/非字符串失败；HTTP/业务异常与服务端耗时缺失均可测试。
- [x] 重复 ingest 同一 session 不重复存储；重试条件有明确测试；Coordinator 和 top_k 无遗留运行入口。
- [x] 运行相关协议和端到端回归；记录基线既有失败与本卡新增失败的区别。

通用检查：`uv run pytest`（按卡选择定向/全量）、`uv run python scripts/check_tasks.py`、`git diff --check`。

## 不要做的事

不新建 server 平台，不加 memory SDK，不统一所有发言人为 user/assistant，不写真实付费实验。

## 备注

- **基线核对**：本地 `HEAD` 为 `dd53dd4`（较 `origin/main` `74331c4` 多 1 个提交，包含文档与任务脚本），工作树原有未提交改动 `M configs/application.yaml`（调整各 benchmark answer `max_tokens`）。基线离线测试为 42 passed / 1 failed，既有失败为 `test_end_to_end_pipeline.py::test_spring_boot_style_yaml_config_and_evaluators`（断言 `membench_prof.answer_llm.max_tokens == 16`，与工作树 `application.yaml` 中 `1024` 不一致）。
- **外部适配脚本依赖审计（`is_last_session` / `top_k` / `COORDINATOR_URL`）**：
  - 检查 `third_party/methods/` 全目录后，仅 `third_party/methods/LightMem/docker/server.py` 包含 MemBridge HTTP 适配层（其余 12 个方法目录无 `/ingest`/`/retrieve` server wrapper；`third_party/` 属本地只读资源，未做修改）。
  - 实质兼容风险：`LightMem/docker/server.py` 第 303–360 行读取 `payload.get("metadata", {}).get("is_last_session", False)`，并仅在 `is_last_session=True` 的最后一条 turn 才向 `LightMemory.add_memory` 传入 `force_segment=True, force_extract=True` 及执行 Phase 3 `construct_update_queue_all_entries()` / `offline_update_all_entries()`。移除 `is_last_session` 后，若继续使用未更新的 `LightMem/docker/server.py` 跑真实 `LightMemory`，消息会停留在 buffer 未强制刷入向量库，且 Phase 3 离线更新不会自动触发（需外部适配脚本改在每次 `/ingest` 结束刷盘或显式调用 `/optimize`，尤其在 HaluMem 流式评测下必须按 session 即时可检索）。
  - `LightMem/docker/server.py` 第 408 行 `top_k = int(payload.get("top_k", 60))` 在缺省 `top_k` 时安全回退到 60；第 490 行 `COORDINATOR_URL` 仅在设置环境变量时触发，未设置时无影响。
- **关键取舍**：
  - HTTP 白名单序列化由 `IngestRequest.to_dict()` / `RetrieveRequest.to_dict()` 显式构造字段字典，不复用内部实体的 `to_dict()`，物理切断 `metadata`、`private_metadata`、`images`、`start_time`/`end_time`、`top_k`、`question_id`；同时从 `Turn` 与 5 个 adapter 中移除 `normalized_role`（`membench` 原 `speaker="agent"` 规范为 `"assistant"`）。
  - `_default_urllib_transport` 区分幂等读请求（`/retrieve`，`retry_on_ambiguous_result=True`，重试 429/502/503/504 与超时/连接错误）和写入请求（`/ingest`，默认 `retry_on_ambiguous_result=False`，仅重试明确未送达的 `429`/`503`/`ConnectionRefusedError`，超时返回 `504` 不盲目重复提交）。
  - 为防止 `LLMProperties` 在测试失败堆栈中打印 `.env` API Key，已将 `LLMProperties.api_key` 设为 `repr=False`。
  - 测试同步移除已退役的 `coordinator` 与本地 gitignored `third_party` LightMem 集成测试；`--eval-run-dir` 兼容测试迁移至 `eval --run-dir`。
- **实测验证结果**：
  - `uv run pytest tests/test_core_conversation_entities.py tests/test_provider_protocol.py tests/test_result_integrity.py -v`：28 passed。
  - `uv run pytest -v`：41 passed, 1 failed（仅基线既有配置断言 `test_spring_boot_style_yaml_config_and_evaluators`，无本卡新增失败）。
  - `uv run python scripts/check_tasks.py`：Task consistency OK: 4 cards。
  - `git diff --check`：仅报告工作树原本未提交的 `configs/application.yaml:2` 行尾空格，本卡改动零异常。
- **未验证事项**：未对真实外部 Memory Server（含 LightMem 容器）或真实付费 LLM API 执行线上联调。
