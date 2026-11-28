---
id: task-001
title: 基线核对、开发规范与协议精简
status: todo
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

- [ ] 严格校验两个请求的实际 JSON 字段，不透传答案、metadata 或题号；具名 speaker 与时间不丢失。
- [ ] 空字符串成功、缺失/非字符串失败；HTTP/业务异常与服务端耗时缺失均可测试。
- [ ] 重复 ingest 同一 session 不重复存储；重试条件有明确测试；Coordinator 和 top_k 无遗留运行入口。
- [ ] 运行相关协议和端到端回归；记录基线既有失败与本卡新增失败的区别。

通用检查：`uv run pytest`（按卡选择定向/全量）、`uv run python scripts/check_tasks.py`、`git diff --check`。

## 不要做的事

不新建 server 平台，不加 memory SDK，不统一所有发言人为 user/assistant，不写真实付费实验。

## 备注

- 本卡是用户已讨论方向的实施计划，尚未执行。若本地基线不同，以实际证据调整范围并记录。
- 验收时追加实际命令、结果、未验事项及关键取舍。
