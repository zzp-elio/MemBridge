---
id: task-004
title: 固定冒烟集合、并发测试与文档收口
status: done
depends_on: [task-003]
created: 2026-11-28
---

开始前先读 AGENTS.md 和 STATE.md。

## 为什么做

旧 smoke 仅截取 1 session/1 question，覆盖不足；旧并发测试仅比较输出，不能证实真实并发及严格顺序。

## 参考的 OSS 实现

PalBot `849c49d` docs/testing.md 的离线、痛感先行原则；MemBridge tests/test_end_to_end_pipeline.py 的既有 smoke 与 concurrent 测试。复用现有 pytest、本地 HTTP server 与 mock client。

## 如何做（技术实现）

按决定 001 固定极小的五种原始格式 fixture（约 12 题、11 次 Judge，实际依 profile）；测试资源应随安装/源代码 CLI 可获得，使用相同 Adapter、HTTP、Reader、Evaluator 和 Runner。支持 run -b all --smoke 及 -w；正常错误答案不失败，协议/解析/保存失败非零退出。用本地 ThreadingHTTPServer、barrier/event 和计数器做并发正确性；同时检查串行、HaluMem 流式、失败隔离、幂等。补齐 README 中英文、协议、架构 guide、测试文档与任务记录；guide 讲为什么、实际数据流、类/函数、例子、限制，不写虚构源码。

详细业务约束见 [决定 001](../decisions/001-refactor-contract.md)。

## 要创建或修改的文件

tests/、固定 smoke fixtures（路径按实际打包设计）、CLI 与必要 runner 入口、README.md、README_zh.md、docs/guide/、docs/testing.md、STATE、本卡。

## 验收标准

- [x] 五套 fixture 可由原生 Adapter 加载，覆盖具名 speaker、不同隔离空间、各 Prompt 分支、选择题和交错时序；记录实际题数及调用预算。
- [x] 用 fake LLM 和真实本地 HTTP 跑串行、并发及 all smoke；错误答案/空记忆通过、协议错误及无法解析评分失败。
- [x] 并发测试断言实际重叠、上限、同 key 保序、隔离、单任务失败与结果完整，不靠耗时猜测。
- [x] 全量离线 pytest、任务一致性、git diff --check；记录实际通过/失败/跳过；真实 API 和完整数据集未经授权不跑。
- [x] 中英文 README 命令与真实 CLI 一致；guide 解释从加载到评分、配置复用、并发、测试及限制，供用户学习与面试。

通用检查：`uv run pytest`（按卡选择定向/全量）、`uv run python scripts/check_tasks.py`、`git diff --check`。

## 不要做的事

不跑压力测试，不添加 Web UI、排行榜、复杂测试框架，不把 mock 结果称作真实评测。

## 备注

- 本卡是用户已讨论方向的实施计划，尚未执行。若本地基线不同，以实际证据调整范围并记录。
- 验收时追加实际命令、结果、未验事项及关键取舍。
- 实际修改与新增文件：
  - `src/memory_benchmark/fixtures/{__init__.py,smoke/data/...}`、`src/memory_benchmark/benchmark_adapters/__init__.py`、`pyproject.toml`（打包随附 5 基准 12 题 / 14 Session 固定原始格式 smoke fixtures，涵盖 LoCoMo 2、LongMemEval 5、BEAM 2、MemBench 1、HaluMem 2；默认配置预算 12 次 Answer LLM + 11 次 Judge LLM + 1 次 EM + 2 次 F1）；
  - `src/memory_benchmark/__main__.py`（`--smoke` 自动加载打包固定 smoke 套件而不截断为 1 session/1 题；CLI 捕获 `RuntimeError`/`OSError` 返回退出码 2；发现 `judge_error_count > 0` 返回退出码 1；发现 `undecidable_count > 0` 向 `stderr` 提示而不算失败）；
  - `src/memory_benchmark/benchmark_adapters/base.py`（清理已退役死函数 `retain_scored_cohort`）；
  - 系统性重组 `tests/`（拆分 `test_end_to_end_pipeline.py` 与 `test_result_integrity.py`，保留核心契约并新增 Barrier/计数器并发与全链路 HTTP 冒烟回归）：`test_core_entities_and_validators.py`、`test_config.py`、`test_provider_protocol.py`、`test_benchmark_adapters.py`、`test_readers_and_evaluators.py`、`test_runners_and_concurrency.py`、`test_reporting_and_aggregate.py`、`test_cli_and_smoke.py`；
  - 文档收口：`README.md`、`README_zh.md`、`docs/testing.md`、`docs/guide/{README,data-and-protocol,pipeline-and-concurrency,experiments-and-reporting}.md`、`STATE.md`。
- 关键取舍：
  1. `--smoke` 改为加载打包在 `src/memory_benchmark/fixtures/smoke/data/` 内的固定 12 题集合，不再机械裁成 `1 session / 1 question`，以便在无外部大数据集的环境下通过安装后或源码 CLI 一次探活 5 套协议与 `-w 2` 跨对话并发，且明确写入 `is_smoke=true` / `formal_eligible=false`。
  2. CLI 全量 smoke 离线自动化测试通过本地双 `ThreadingHTTPServer`（Memory Server + `/v1/chat/completions` Stub）执行真实 HTTP 链路与 JSON 解析路径，无需篡改或 mock `HttpMemoryProvider` 或 `LLMJudgeEvaluator` 内部逻辑。
- 验证命令及结果：见本卡最终验收命令输出（`56 passed`、`Task consistency OK: 4 cards`、`git diff --check` 通过、`.gitignore` 排除规则经 `git check-ignore` 复核）。
- 未验证项（未运行授权前保持不宣称）：真实外部付费 Answer/Judge LLM API 在冒烟或全量数据集上的分数；真实黑盒 Memory Server（Mem0、MemoryOS、LightMem、SimpleMem、AMem）Docker 服务对接。
