# 执行流水线、流式因果与并发调度

## 1. 静态 vs 流式调度：同一主循环处理两种因果边界

[`src/memory_benchmark/runners/prediction.py`](../../src/memory_benchmark/runners/prediction.py) 中的 `_execute_single_conversation` 以同一条闭环同时覆盖静态基准与 HaluMem QA 流式基准：

```mermaid
flowchart TD
    S["遍历 Conversation.sessions (按原始升序)"] --> I["POST /ingest (等待 200 成功)"]
    I --> CHK{"当前 session_id 是否绑定流式问题?"}
    CHK -->|是| Q_INT["按序执行该 session 后的 Questions<br/>(HaluMem 交错因果点)"]
    CHK -->|否| NEXT["继续下一 session"]
    Q_INT --> NEXT
    NEXT --> DONE{"所有 session 结束?"}
    DONE -->|否| S
    DONE -->|是| TAIL["执行无 after_session_id 的尾部问题<br/>(LoCoMo / LongMemEval / BEAM / MemBench)"]
```

- **时间绑定校验**：`validate_conversation()` 与 `_execute_single_conversation()` 均校验 `after_session_id` 必须非空且存在于前序 `session_id` 中，否则抛 `DatasetValidationError`。
- **流式执行限制**：`HaluMemAdapter` 与 `configs/benchmarks/halumem.yaml` 标记 `streaming=true`；CLI 启动前与 `run_predictions` 均拒绝在流式数据上执行独立 `ingest` 或 `query`，防止先写完全部历史再补查过去，破坏因果隔离。
- **裁剪自适应**：若使用 `--max-sessions` 截断会话，`_slice_dataset()` 同步剔除绑定到被删 session 的问题。

## 2. Conversation 级并发与单一写入边界

- 默认 `--max-workers 1`（串行执行）；当 `max_workers > 1` 时，仅通过 `ThreadPoolExecutor` 在**不同 Conversation** 之间并发，每个 Worker 内部严格同步串行推进同一 `isolation_key` 下的所有 `ingest` / `retrieve`。
- **按 Conversation 增量保存**：每当主线程从循环或 `as_completed` 收到一个完成的 Conversation，立刻由主线程单一写入方经 `JsonlWriter` 将其预测记录和检索上下文追加写入 `method_predictions.jsonl` 与 `answer_prompts.prediction.jsonl` 并更新 `conversation_status.json`；执行结束（包括异常进入 `finally`）后按原始数据集索引排序，执行原子覆盖写回 `atomic_write_jsonl` 保证对外产物确定性有序。
- **单任务故障隔离与可观测性**：某个 Conversation 失败记录到 `conversation_status.json`、脱敏后的 `logs/events.jsonl` 与 `logs/run.log`，不阻断同一批次其余 Conversation 的执行（当全部 Conversation 均失败时抛首个异常中止）。[`RunLogger` & `ExperimentProgress`](../../src/memory_benchmark/utils/run_logger.py) 统一向 `stderr` 输出交互式 Rich 进度条（非 TTY/CI 自动降级为节流纯文本），`stdout` 保持纯净 JSON 输出。

## 3. Answer 生成与双模式 Judge 评分

- **显式上下文超限处理**：[`OpenAICompatibleAnswerLLMClient`](../../src/memory_benchmark/readers/answer.py) 支持在配置中声明 `max_context_tokens`，超过时显式抛出 `ContextLengthExceededError` 并禁止静默裁剪，服务端返回 `context_length_exceeded` 亦映射为同一领域异常。
- **三类通用评分器**（[`src/memory_benchmark/evaluators/`](../../src/memory_benchmark/evaluators/)）：
  - `ExactMatchEvaluator`：完整选项标识匹配（如 `(B)`/`B.` -> `B`，拒绝整句误包含）与归一化精确匹配；
  - `F1Evaluator`：词袋 Token F1 基线；
  - `LLMJudgeEvaluator`：Pydantic `BinaryJudgeEvaluation`（LoCoMo/LongMemEval/HaluMem 二元模式支持 CORRECT、WRONG、UNDECIDABLE）与 `RubricJudgeEvaluation`（BEAM 开启 `per_rubric=True`，对每条 rubric 项逐条调用 JSON judge 输出 `1.0/0.5/0.0` 后对整题求均值；`event_ordering` 额外按 `compute_metrics.py` 计算基于 `align_with_llm` 的 Precision/Recall/F1、Kendall `tau_norm` 与 `final_score` 并独立落盘记录）。遇到缺失锚点或任一 rubric 项无法裁决时整题路由为 `UNDECIDABLE`（排除出可判分均分并标 `provisional=true`），调用失败或无法解析记为 `JUDGE_ERROR`（CLI 返回非零退出码）。

## 4. 适用范围与限制

- **HaluMem 任务覆盖边界**：当前 Adapter 与流水线仅覆盖 HaluMem 官方 4 个子任务中的 Question Answering，未复现 Memory Extraction / Updating / Conflict Detection 独立子评测（详见 [Benchmark 协议审计](../research/benchmark-protocols.md)）。
- **并发可比性**：提升 `-w` 会影响客户端排队与 Memory Server 竞争延迟；效率指标与准确率分开呈现，`mean_retrieve_latency_ms` 等指标不与能力分合并。
