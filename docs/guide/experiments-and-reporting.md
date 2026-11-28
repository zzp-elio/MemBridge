# 实验产物、兼容性校验与双模式统计

## 1. 分层配置与有效快照

配置加载由 [`src/memory_benchmark/core/config.py`](../../src/memory_benchmark/core/config.py) 负责：

1. 全局默认：[`configs/application.yaml`](../../configs/application.yaml)（Answer/Judge LLM 基础连接与共享基线）；
2. Benchmark 专属：[`configs/benchmarks/*.yaml`](../../configs/benchmarks/locomo.yaml)（各自 `variant`、`streaming`、默认 `metrics`、Answer/Judge Prompt 与 `max_tokens`）；
3. 融合套件契约：[`configs/suite.yaml`](../../configs/suite.yaml)（固定 5 基准 `variant`、融合主指标 `llm_judge`/`exact_match`、0..1 分值尺度与 `micro_average` 规则）。

`BenchmarkProfile.protocol_snapshot()` 与 `AppConfig.redacted_snapshot()` 自动剥离或遮蔽 `api_key`，保证密钥绝不写入 `manifest.json`、`summary*.json` 或日志。

## 2. 阶段复用与防陈旧锁（`manifest.json` + SHA-256）

一次完整或分阶段实验在 `outputs/<run_id>/` 下生成标准产物：

- `manifest.json`：区分非语义运行时信息（`max_workers`、`server_url`、`timeout_seconds`、`git_commit`）、调用方声明的 `memory_server`（`declared_method`、`declared_version`，框架无法验证黑盒内部）、数据集身份（`question_set_sha256`、`data_identity`）以及 `shared_protocol`；分阶段在 `stages.ingest` / `stages.query` / `stages.answer` / `stages.eval` 记录**该阶段实际生效配置**。
- **静态 `ingest` -> `query` 复用核验**：`_verify_prior_ingest_for_query()` 验证目标 `run_dir` 存在已完成 `ingest` 的 `manifest.json` 与 `conversation_status.json`，且 `benchmark_name`、`benchmark_variant` 与 `question_set_sha256` 一致（注：只能校验本地产物状态，不能证明黑盒远程记忆库仍未重启清空）。
- **离线重答 `answer` 与离线重评 `eval`**：
  - `membridge answer --run-dir ...` 读取 `public_questions.jsonl` 与 `answer_prompts.prediction.jsonl` 中的 `formatted_memory` 重新调用 Answer LLM，**零次访问 Memory Server**，并刷新 `manifest["prediction_file_sha256"]`。
  - `membridge eval --run-dir ...` 将实际执行的 Judge 模型、温度、Prompt 指纹写入 `summary.<metric>.json` 与 `manifest["stages"]["eval"][metric]`，同时关联当时被评分的 `prediction_file_sha256`；一旦用户后续离线重答，未重新 `eval` 的旧评分文件会被 `aggregate` 识别为陈旧产物并拒绝。

## 3. 双模式统计：原生报告 vs 6 类融合报告

| 报告类型 | 实现函数 | 题目范围与均值规则 | 典型输出 |
|---|---|---|---|
| **原生独立报告** | [`reporting/native.py::build_native_report`](../../src/memory_benchmark/reporting/native.py) | 保留全部官方有效题（包括不能映射六类的原生题） | 按原生 `category` 分组、`official_scope_note`、LongMemEval 额外附带 `task_averaged_score`、独立 `efficiency_metrics` + `answer_llm_usage` |
| **6 类融合报告** | [`reporting/fusion.py::aggregate_suite_runs`](../../src/memory_benchmark/reporting/fusion.py) | 显式 `--runs` 传入 5 基准；仅保留 `UnifiedCapability` 6 类；复合键 `(benchmark, variant, question_id)` 去重；**全题池逐题等权 `micro_average`** | 总微平均分、6 类微平均分、期望/已执行/已计分题数与 `scoring_coverage`、缺失与 `UNDECIDABLE` 计数、各基准贡献与 `formal_eligible` 标记 |

### 为什么融合不能把五个 Benchmark 均值直接取平均？

五家 Benchmark 映射到 6 类的题量极不均衡（例如 MemBench 与 HaluMem 各自上千题，BEAM 仅约 280 题）。如果直接做宏平均，280 题的小基准每道题权重会变成大基准的 5 倍以上。融合主分与能力分均以**进入 6 类题池的所有单题等权**计算：

$$\text{Score}_{\text{micro}} = \frac{\sum_{b \in \text{suite}} \sum_{q \in Q^{\text{mapped}}_b} s_{b,q}}{\sum_{b \in \text{suite}} |Q^{\text{mapped}}_b|}$$

缺失预测记为 `0.0` 并留在分母；`UNDECIDABLE` 与 `JUDGE_ERROR` 从可判均分分子分母扣除，同时使 `provisional = true`、`formal_eligible = false`，绝不通过临时删题虚增得分。

### 正式聚合准入门禁

`aggregate_suite_runs(..., allow_diagnostic=False)` 仅接受显式指定的 run 目录，并在遇到以下任一情况时直接拒绝产出正式融合报告（可通过 `--diagnostic` 生成带 `provisional=true` 与 `diagnostic_reasons` 的非正式诊断视图）：

- 缺少 5 个 suite Benchmark 中的任何一个或存在重复 Benchmark/重复复合键；
- `is_smoke=true`、`is_mock=true`、`dataset_was_truncated=true` 或存在缺失/`UNDECIDABLE`/`JUDGE_ERROR`；
- 任意 run 存在失败对话或 `prediction_file_sha256` 与评分摘要不一致；
- 跨 run 的 `memory_server` 声明、共享全局 LLM、主指标、`variant`、Prompt 指纹或 Judge 温度/模型配置不一致。
