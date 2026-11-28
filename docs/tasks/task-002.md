---
id: task-002
title: 原生数据与评测协议、执行流水线重构
status: todo
depends_on: [task-001]
created: 2026-11-28
---

开始前先读 AGENTS.md 和 STATE.md。

## 为什么做

当前 adapter.load 前置筛题导致原生评测不完整；流式 benchmark 可被全量 ingest/query 破坏时序；Prompt 是否忠实于上游尚未验证。

## 参考的 OSS 实现

核查五个 Benchmark 官方数据和评测代码，实际 commit、文件及证据记录到 docs/research/benchmark-protocols.md。现有配置和原生题型映射只是待核基线。参考 AML README 的 event-order streaming，但不要求复制其平台架构。

## 如何做（技术实现）

先逐个核实原生题型、任务范围、数据 variant、时间字段、官方 Answer/Judge/EM 等规则。移动六类过滤至融合选择/统计层，审计 LoCoMo 内部过滤、LongMemEval abstention、BEAM rubric、MemBench 选项与 HaluMem QA 时点；修正已证实的语义偏差并记录差异。配置拆为全局与每 Benchmark profile，来源明确、有效配置可打印脱敏。保留一条主流水线；精简重复 ingest 逻辑和 CLI 业务混杂；以 after_session_id 调度，拒绝不存在的时点和错误的流式分阶段操作。默认保序串行，Conversation 间有限并发。

详细业务约束见 [决定 001](../decisions/001-refactor-contract.md)。

## 要创建或修改的文件

benchmark_adapters/、core/capabilities.py、core/validators.py、core/config.py、configs/、readers/、evaluators/、runners/、CLI 与相关 tests；调研文档及本卡。

## 验收标准

- [ ] 独立评测保留官方口径下题目（包括无法映射六类的题），输出原生类别；不宣称未覆盖的官方子任务已支持。
- [ ] 五种 profile 解析、Prompt 分支、选项传递和评分规则均有离线回归；记录所有无法确认的上游差异。
- [ ] 静态 run 与分阶段语义一致；HaluMem 请求顺序为 ingest→retrieve→下一 ingest，且非法 query 模式启动前失败。
- [ ] 失败的 Conversation 不阻断其他任务；默认单线程及 worker 配置仍可用。

通用检查：`uv run pytest`（按卡选择定向/全量）、`uv run python scripts/check_tasks.py`、`git diff --check`。

## 不要做的事

不为每个 benchmark 重写完整 runner，不随意统一 Prompt 或指标，不引入新任务类别或新 benchmark。

## 备注

- 本卡是用户已讨论方向的实施计划，尚未执行。若本地基线不同，以实际证据调整范围并记录。
- 验收时追加实际命令、结果、未验事项及关键取舍。
