---
id: task-002
title: 原生数据与评测协议、执行流水线重构
status: done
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

- [x] 独立评测保留官方口径下题目（包括无法映射六类的题），输出原生类别；不宣称未覆盖的官方子任务已支持。
- [x] 五种 profile 解析、Prompt 分支、选项传递和评分规则均有离线回归；记录所有无法确认的上游差异。
- [x] 静态 run 与分阶段语义一致；HaluMem 请求顺序为 ingest→retrieve→下一 ingest，且非法 query 模式启动前失败。
- [x] 失败的 Conversation 不阻断其他任务；默认单线程及 worker 配置仍可用。

通用检查：`uv run pytest`（按卡选择定向/全量）、`uv run python scripts/check_tasks.py`、`git diff --check`。

## 不要做的事

不为每个 benchmark 重写完整 runner，不随意统一 Prompt 或指标，不引入新任务类别或新 benchmark。

## 备注

- 本卡是用户已讨论方向的实施计划，尚未执行。若本地基线不同，以实际证据调整范围并记录。
- 验收时追加实际命令、结果、未验事项及关键取舍。
- 实际修改文件：
  - `configs/application.yaml`（仅保留全局默认与共享规则基线，清理尾随空格）与新建 `configs/benchmarks/{locomo,longmemeval,beam,membench,halumem}.yaml`；
  - `src/memory_benchmark/core/config.py`（加载分片配置、新增 `max_context_tokens`、`to_redacted_dict()`、`redacted_snapshot()`、`default_variant`、`streaming`、`default_metrics`）；
  - `src/memory_benchmark/core/formatting.py`（`list` 类型如 `rubric` 按 `- item` 条目渲染，兼容 `rubric`/`key_points` 别名）；
  - `src/memory_benchmark/core/validators.py`（校验 `after_session_id` 必须非空且存在于前置 session 中）；
  - `src/memory_benchmark/core/exceptions.py` & `core/__init__.py`（新增 `ContextLengthExceededError`，超长明确失败、不做静默截断）；
  - `src/memory_benchmark/benchmark_adapters/base.py`、`membench.py`、`halumem.py`（移除 `load()` 前置 `retain_scored_cohort` 剔除，改在 `dataset.metadata` 记录可映射/未映射计数；修复 `MemBenchAdapter(limit=...)` 跳过未映射题目导致的空转；`HaluMemAdapter` 标记 `streaming=True` 并将 `evidence_memory_contents` 注入 `key_memory_points`）；
  - `src/memory_benchmark/readers/answer.py`、`runners/prediction.py`、`__main__.py`（`max_context_tokens` 显式校验；拒绝未知 `after_session_id` 与流式分阶段 `ingest`/`query`；`-V/--variant` 与 `--print-config`；`--max-sessions` 裁剪时同步过滤超界 `after_session_id` 问题；去重串行/并发循环）；
  - `docs/research/benchmark-protocols.md` & `docs/research/README.md`（逐项核实 5 大 benchmark 本地上游源码与真实数据分布并记录差异）；
  - `tests/test_end_to_end_pipeline.py` & `tests/test_task002_protocols.py`。
- 关键取舍：
  1. `BenchmarkAdapter.load()` 保留 `retain_scored_cohort` 工具函数定义（待 task-003 融合筛选层收口再清理或迁移），但主加载路径不再删减无法映射六类的官方题目，避免破坏独立评测完整性。
  2. BEAM Judge 采用单次三档 rubric (`CORRECT=1.0 / PARTIAL=0.5 / WRONG=0.0`) 并注入官方 `rubric` 列表；HaluMem 明确限定为 QA-only 流式评测，不宣称支持上游另外 3 个抽取/更新子任务；LoCoMo 保留 cat 1–4（1,540 题，含 96 道无法映射六类的 cat 3 open-domain），排除无 `answer` 的 cat 5；LoCoMo 提示词注明源自 Mem0/LightMem 社区协议而非 `locomo-main`。
- 验证命令及结果：`uv run pytest -v && uv run python scripts/check_tasks.py && git diff --check` -> `50 passed in 9.50s`，`Task consistency OK: 4 cards`，`git diff --check` 无输出通过（零外部 LLM API，包含本地 `data/` 五基准全量/抽样离线加载验证）。
- 未验证项：真实外部 LLM API（Answer/Judge）与真实黑盒 Memory Server 在全量五基准上的端到端运行不在本卡离线验收范围内。
