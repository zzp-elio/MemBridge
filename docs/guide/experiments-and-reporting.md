# 实验产物、兼容性校验与双模式统计

## 1. 分层配置与有效快照

配置加载由 [`src/memory_benchmark/core/config.py`](../../src/memory_benchmark/core/config.py) 负责：

1. 全局默认：[`configs/application.yaml`](../../configs/application.yaml)（Answer/Judge LLM 基础连接与共享基线）；
2. Benchmark 专属：[`configs/benchmarks/*.yaml`](../../configs/benchmarks/locomo.yaml)（各自 `variant`、`streaming`、默认 `metrics`、Answer/Judge Prompt 与 `max_tokens`）；
3. 融合套件契约：[`configs/suite.yaml`](../../configs/suite.yaml)（固定 5 基准 `variant`、融合主指标 `llm_judge`/`exact_match`、0..1 分值尺度与 `micro_average` 规则）。

`BenchmarkProfile.protocol_snapshot()` 与 `AppConfig.redacted_snapshot()` 自动剥离或遮蔽 `api_key`，避免将密钥写入 `manifest.json`、`summary*.json` 或日志。

## 2. 阶段复用与结果一致性（`manifest.json` + SHA-256）

一次完整或分阶段实验在 `outputs/<run_id>/` 下生成标准产物：

- `manifest.json`：区分非语义运行时信息（`max_workers`、`server_url`、`timeout_seconds`、`git_commit`）、调用方声明的 `memory_server`（`declared_method`、`declared_version`，框架无法验证黑盒内部）、数据集完整身份指纹（`dataset_sha256`、`question_set_sha256`、`data_identity`）以及 `shared_protocol`；分阶段在 `stages.ingest` / `stages.query` / `stages.answer` / `stages.eval` 记录**该阶段实际生效配置**。
- **静态 `ingest` -> `query` 复用核验**：`_verify_prior_ingest_for_query()` 严格校验目标 `run_dir` 存在已完成 `ingest` 的 `manifest.json` 与 `conversation_status.json`，校验 `benchmark_name`、`benchmark_variant`、`is_smoke`、`dataset_was_truncated`、`provider_method`、覆盖 Session/Turn/时间与 Question/options 的 `dataset_sha256` / `question_set_sha256` 一致性，以及全部目标对话均已完成 `ingest`。若 `query` 省略 `--server-method`/`--server-version` 则自动继承 `ingest` 声明，显式传冲突声明直接报错；若 `--server-url` 发生变化则向 `stderr` 输出警示（不阻断，远程服务端持久化状态仍由用户负责）。
- **静态 `ingest --resume` 恢复核验**：`_verify_prior_ingest_for_resume()` 共用 `_verify_prior_ingest_identity()` 校验原 Run ID、benchmark/variant、全量数据集与题目指纹、截断/smoke 标记及服务声明一致性，并拒绝流式 Benchmark、已完成 `ingest`、非 `ingest` 来源（`run`/`smoke`）或已有后续阶段（`query`/`answer`/`eval`）产物的目录。恢复时按数据集原始顺序从头重发全部 Session，由服务端基于 `(isolation_key, session_id)` 持久成功记录跳过已入库批次；非原子写入副作用及含去重响应在内的耗时口径须由使用者确认并在 `manifest["stages"]["ingest"]` 中标注 `resumed: true`。
- **离线重答 `answer` 与离线重评 `eval`**：
  - `membridge answer --run-dir ...` 读取 `public_questions.jsonl` 与 `answer_prompts.prediction.jsonl` 中的 `formatted_memory` 重新调用 Answer LLM，**零次访问 Memory Server**，并刷新 `manifest["prediction_file_sha256"]`。
  - `membridge eval --run-dir ...` 将实际执行的 Judge 模型、温度、`evaluator_mode`、`per_rubric`、`compute_event_ordering` 与 Prompt 指纹写入 `summary.<metric>.json` 与 `manifest["stages"]["eval"][metric]`，同时关联当时被评分的 `prediction_file_sha256`；一旦用户后续离线重答或修改预测文件，未重新 `eval` 的旧评分会被 `aggregate` 重新计算磁盘 SHA-256 并拦截。

## 3. 双模式统计：原生报告 vs 6 类融合报告

| 报告类型 | 实现函数 | 题目范围与均值规则 | 典型输出 |
|---|---|---|---|
| **原生独立报告** | [`reporting/native.py::build_native_report`](../../src/memory_benchmark/reporting/native.py) | 保留所选范围内的原生题目（包括不能映射六类的原生题）；六类 `capability` 标签仅随逐题 `public_questions.jsonl` 与 `answer_scores.<metric>.jsonl` 落盘 | 按原生 `category` 分组、`official_scope_note`、BEAM 独立附带 `event_ordering_metrics`、LongMemEval 额外附带 `task_averaged_score` 与 `abstention_accuracy`、独立 `efficiency_metrics` + `answer_llm_usage` |
| **6 类融合报告** | [`reporting/fusion.py::aggregate_suite_runs`](../../src/memory_benchmark/reporting/fusion.py) | 显式 `--runs` 传入 5 基准；仅保留 `UnifiedCapability` 6 类（逐题等权，BEAM 按整题均值入池）；复合键 `(benchmark, variant, question_id)` 去重；**全题池逐题等权 `micro_average`** | 总微平均分、6 类微平均分、期望/已执行/已计分题数与 `scoring_coverage`、缺失与 `UNDECIDABLE` 计数、各基准贡献与 `formal_eligible` 标记 |

### 为什么融合不能把五个 Benchmark 均值直接取平均？

五个 Benchmark 映射到 6 类的题量极不均衡（例如 MemBench 1,600 题与 HaluMem 1,952 题，BEAM 仅 280 题）。如果直接做宏平均，小基准每道题权重会变成大基准的 5 倍以上。融合主分与能力分均以**进入 6 类题池的所有单题等权**计算：

$$\text{Score}_{\text{micro}} = \frac{\sum_{b \in \text{suite}} \sum_{q \in Q^{\text{mapped}}_b} s_{b,q}}{\sum_{b \in \text{suite}} |Q^{\text{mapped}}_b|}$$

缺失预测记为 `0.0` 并留在分母；`UNDECIDABLE` 与 `JUDGE_ERROR` 从可判均分分子分母扣除，同时使 `provisional = true`、`formal_eligible = false`，此类结果仅用于诊断。

### 正式聚合条件

`aggregate_suite_runs(..., allow_diagnostic=False)` 仅接受显式指定的 run 目录，并在遇到以下任一情况时直接拒绝产出正式融合报告（可通过 `--diagnostic` 生成带 `provisional=true` 与 `diagnostic_reasons` 的非正式诊断视图）：

- 缺少 5 个 suite Benchmark 中的任何一个或存在重复 Benchmark/重复 `question_id`；
- 必要 artifacts（`public_questions.jsonl`、`evaluator_private_labels.jsonl`、`method_predictions.jsonl`、`answer_prompts.prediction.jsonl`、`summary.<primary_metric>.json`、`answer_scores.<primary_metric>.jsonl`）缺失、ID 集合不一致或总量/映射题数/`public_questions.jsonl` 重算 `question_set_sha256` 偏离 `configs/suite.yaml` 固定套件题池；
- `is_smoke=true`、`is_mock=true`、`dataset_was_truncated=true` 或直接从 `answer_scores` 现场核对出缺失/`UNDECIDABLE`/`JUDGE_ERROR`；
- 任意 run 存在失败对话，或磁盘 `method_predictions.jsonl` 现算 SHA-256 与 `manifest`/`summary.<metric>.json` 不一致；
- `memory_server.declared_method` 或 `declared_version` 为 `undeclared`/空，或跨 run 的 `memory_server` 声明、`streaming`、`variant`、Prompt 指纹、Judge 模式（含 `per_rubric`、`compute_event_ordering`）或有效 `answer_llm`/`judge_llm` 语义配置不一致。
