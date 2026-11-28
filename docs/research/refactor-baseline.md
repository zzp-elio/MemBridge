# 重构前基线（2026-11-28）

MemBridge GitHub main `74331c47e95072566596a3ea458ce69479e7dc94`：[源码树](https://github.com/zzp-elio/MemBridge/tree/74331c47e95072566596a3ea458ce69479e7dc94)。以下是阅读所得，不代表本地运行验证。

- `core/provider_protocol.py`：IngestRequest.to_dict 调用 Session.to_dict；RetrieveRequest 有 top_k、question_id、metadata；urllib transport 有有限重试与 Idempotency-Key；Mock 以 question_id 返回预置内容。示例 `examples/memory_server.py` 是内存全文拼接。
- `core/entities.py`：Turn 有 normalized_role/images/metadata；Session.to_dict 排除 private_metadata 但传普通 metadata；Question 与 GoldAnswerInfo 分离。
- `benchmark_adapters/base.py::load` 调用 retain_scored_cohort 删除无法映射题；`locomo.py` 另有 adversarial 过滤，_turn_from_raw 保留 speaker 且内联 blip_caption；`halumem.py::_questions_from_raw` 设置 after_session_id。
- `runners/prediction.py::_execute_single_conversation` 按 Session 交错答题；skip_ingest 时将绑定问题全部移至尾部。run_predictions 使用 ThreadPoolExecutor、按索引汇总并于末尾原子写出。`_retrieve_and_answer_question` 保存 formatted_memory 和 answer_prompt。
- `runners/evaluation.py::calculate_score_statistics` 缺预测记零、UNDECIDABLE 与 JUDGE_ERROR 排除自动均分；`evaluators/__init__.py` 为 BEAM 选 rubric、其余 binary。现有融合口径有待明确。
- `__main__.py` 兼有参数、数据选择、配置初始化、run_id、执行调度；现有 manifest 记录部分模型/Prompt/git 配置，尚不足以证明跨 run 完全兼容。`coordinator/context.py` 默认 FakeAnswerLLMClient，CLI 无 Coordinator 启动子命令。
- `configs/application.yaml` 有全局配置、五套 profile；HaluMem Answer 继承默认，LoCoMo Judge 解释与 JSON 约束需核查；上游原始规则尚未逐个验证。
- `tests/test_end_to_end_pipeline.py::test_concurrent_conversation_prediction_runner` 比较串行和并行输出，未直接证明请求重叠。现有 GitHub Actions [记录](https://github.com/zzp-elio/MemBridge/actions/runs/41213475716) 通过，不代表全量真实实验成功。

开发治理参考 PalBot [849c49d](https://github.com/zzp-elio/PalBot/tree/849c49daf4738c1dfd8bf28387a647616fe13c74) 的 AGENTS.md、STATE.md、docs/tasks/task-105.md、docs/decisions/README.md、docs/testing.md 与 docs/guide/README.md。只继承文档职责与工作方式，不复制 Agent 架构。

AML [公开仓库 README](https://github.com/AML-memory/agent-memory-leaderboard/tree/44c725793fec72b9c9e90a1e85cc1093377d39c8) 说明 Add/Search、平台答题评分、流式时序及同契约比较。MemBridge 定位为本地自由实验工具，不与公共排行榜竞争。未审查 AML 未公开基础设施。
