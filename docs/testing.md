# MemBridge 测试说明

> 默认离线 `uv run pytest` **不调用任何外部 LLM API 或远程 Memory Server**：全部自动化验证通过本地 `MockMemoryProvider`、本地 loopback `ThreadingHTTPServer`、本地 Fake OpenAI `/v1/chat/completions` Stub 与离线人工合成分数完成。

## 1. 测试运行命令

```bash
# 运行全部默认离线单测与集成测试（自动跳过需要本地 data/ 且标记 not api）
uv run pytest -v

# 在隔离临时环境中验证 Mem0 OSS Wrapper FastAPI 入口及 mem0ai==2.0.4 接口（不修改根依赖）
uv run --isolated --no-project --with-requirements integrations/mem0/requirements.txt --with pytest python -m pytest -v integrations/mem0/test_app.py

# 按标记分层运行
uv run pytest -m unit -v
uv run pytest -m integration -v

# 任务卡与文档一致性检查
uv run python scripts/check_tasks.py
git diff --check
```

## 2. 按业务模块组织的测试索引

| 测试模块 | 验证的核心行为 | 覆盖的异常情况 |
|---|---|---|
| [`tests/test_core_entities_and_validators.py`](../tests/test_core_entities_and_validators.py) | `Question`/`Session`/`Conversation`/`Dataset` 公私隔离；`after_session_id` 引用校验；6 类能力映射与未映射返回 `None`；安全模板变量注入与列表型 rubric 渲染 | 标准答案/私有 metadata 泄露给被测方；未知 `after_session_id` 静默滑成尾题；Prompt 出现 `{...}` 残留或 JSON 花括号引发 `KeyError` |
| [`tests/test_config.py`](../tests/test_config.py) | 嵌套环境变量占位符解析；`configs/application.yaml` + `configs/benchmarks/*.yaml` + `configs/suite.yaml` 层级覆盖；API Key 脱敏；`--print-config` | `api_key` 明文进入日志/traceback/snapshot；profile 配置覆盖失效；单 benchmark 默认 `variant`/`metrics`/`streaming` 读取错误 |
| [`tests/test_provider_protocol.py`](../tests/test_provider_protocol.py) | `Result[T]` 成功与错误语义；`IngestRequest`/`RetrieveRequest` 严格 JSON 字段白名单；空记忆 `""` 与非字符串/缺失 `formatted_memory` 区分；读写差异化重试边界；`latency_ms` 不被客户端耗时覆盖；`examples/memory_server.py` 真实 HTTP Socket 往返 | 透传 `metadata`/`top_k`/`question_id`/`is_last_session`；将空记忆误判崩溃或忽略非字符串协议错；对已提交超时的 `/ingest` 盲目重试导致重复写入；缺失服务端耗时时伪造为客户端时间 |
| [`tests/test_benchmark_adapters.py`](../tests/test_benchmark_adapters.py) | 原生 Adapter 保留未映射 6 类题目并统计 `mapped_six_capability_question_count`/`unmapped_question_count`；5 套打包 smoke fixture 通过正式原生 Adapter 加载；本地 `data/` 完整五基准加载与 HaluMem `key_memory_points` 注入 | `load()` 前置删题破坏独立评测；`MemBenchAdapter(limit=1)` 遇到未映射题空转；smoke fixture 格式与真实上游 Adapter 契约脱节 |
| [`tests/test_readers_and_evaluators.py`](../tests/test_readers_and_evaluators.py) | `ExactMatch` 整 token 选择题判分；Pydantic 双模式 (`binary` vs `rubric` 0/0.5/1.0) 与 `UNDECIDABLE`/`JUDGE_ERROR`；BEAM 逐条 `rubric` 均值、原生 `score` JSON 兼容、partial `JUDGE_ERROR`/`UNDECIDABLE` 整题升级、`event_ordering` LLM 对齐 P/R/F1 与 Kendall `tau_norm`；LongMemEval `task_judge_prompts` & `Current Date` / HaluMem `key_memory_points` / MemBench 选项拼接；`ContextLengthExceededError` 显式报错 | 二元裁判输出非法 `PARTIAL`；BEAM 把整题揉成单次 judge 或吞掉 rubric 错误；模型上下文超限静默裁剪；LongMemEval 拒答/时序与 BEAM 事件排序走错规则 |
| [`tests/test_runners_and_concurrency.py`](../tests/test_runners_and_concurrency.py) | 全流程 Runner、非 200 报错、客户端 vs 服务端耗时分离、缺失记 0 与 `UNDECIDABLE` 统一分母、BEAM `event_ordering` 调用异常传播至 `provisional`、独立报告按原生题型统计、静态 `run` 与 `ingest`+`query`+`eval` 语义等价；HaluMem 严格交错与禁拆段；`ThreadingHTTPServer` + `threading.Barrier` 并发测试（静态 `w=2/3` 与流式 503 重试/单对话故障隔离） | 用睡秒数猜并发导致假阳性；同一 `isolation_key` 内乱序或泄露未来 session；独立 `summary` 误混入六大能力分；事件对齐失败被静默标为正式通过；单对话失败丢失整批 |
| [`tests/test_reporting_and_aggregate.py`](../tests/test_reporting_and_aggregate.py) | Conversation 增量持久化；静态 `query` 复用与静态 `ingest --resume` 身份/状态守卫（流式、已完成、非 ingest、下游存在、指纹与声明冲突拒绝及 URL 告警）；离线 `answer`/`eval` 记录 `per_rubric`/`compute_event_ordering` 与真实配置并检测磁盘预测 SHA-256 篡改；LongMemEval `task_averaged_score` 与 BEAM `event_ordering_metrics` 原生汇总；默认 `configs/suite.yaml` 拒绝小样本及基于独立 `suite_path` 的正式准入与 `--diagnostic` | 误用 5 基准均分的宏平均；`query` 或 `--resume` 漏检篡改/阶段错配/显式冲突；小样本、`undeclared` 或 `event_ordering` 对齐异常混入正式聚合；离线重答/篡改预测后误聚合旧评分 |
| [`tests/test_mem0_integration_wrapper.py`](../tests/test_mem0_integration_wrapper.py) | Mem0 OSS 参考 Wrapper HTTP 契约、空白 `isolation_key` 400 拒绝、完整 Session 一次 `add`、speaker/有效时间（含 LoCoMo 具名角色与 `session_time` 透传）转换、SQLite `synchronous=FULL` 与事务异常回滚、检索忽略 `created_at` 与合法空结果、SDK 异常 500 传播、重启幂等去重、跨空间并行写与 `ingest --resume -> query -> eval` 及五基准 smoke 链路 | 非标准角色静默丢失；重复 Session 复调 LLM 提取；SDK 报错或写入异常仍误写成功表；`--resume` 补写后破坏声明继承或重复放行已完成恢复 |
| [`tests/test_progress_and_logging.py`](../tests/test_progress_and_logging.py) | URL/凭据/Prompt/记忆字段与 Rich markup 脱敏；TTY Rich `Progress` 与非 TTY 纯文本节流切换（零 ANSI 控制符/`stdout` 零污染）；运行期活跃 `workers` 与单失败诊断；HTTP/Judge 重试日志与 `events.jsonl`；HaluMem 双阶段流式进度；BEAM 评估与 `KeyboardInterrupt` 进度清理 | `stderr` 进度条破坏 `stdout` JSON；密钥/Prompt 泄露至日志；重复发 `conversation_failed` 事件；BEAM 多 rubric 膨胀或吞掉中断 |
| [`integrations/mem0/test_app.py`](../integrations/mem0/test_app.py) | 独立隔离环境中验证 `mem0ai==2.0.4` 发行包 `Memory.add`/`Memory.search` 签名、`MemoryConfig` Pydantic schema 及 FastAPI `/health`/`/ingest`/`/retrieve` 路由与状态码 | `mem0ai` 发行包参数漂移（如 `search` 误传顶层 `user_id`）；`load_mem0_runtime_config()` 与 `MemoryConfig` 冲突；畸形 JSON 返回 422 而非标准 400 `Result` |
| [`tests/test_cli_and_smoke.py`](../tests/test_cli_and_smoke.py) | 全量 CLI 子命令参数、run_id 冲突拒绝与流式分阶段守卫；真实本地 HTTP 服务 + 本地 Fake `/v1/chat/completions` Stub 跑通五基准 12 题固定 smoke (`w=1` 与 `w=2`，含 BEAM 逐条 rubric 13 次 JSON Judge 与 `event_ordering` 等价对齐)；合法空记忆/错答/`UNDECIDABLE` 与协议错/`JUDGE_ERROR`/BEAM `event_ordering` 调用失败/目录冲突退出码；README 与指南链接防漂移 | CLI 静默吞掉协议、裁判解析或事件对齐失败并返回 0；`run -b all --smoke` 遗漏分支；文档路径漂移 |

## 3. 固定冒烟测试集 (`--smoke`)

冒烟原始数据打包在 `src/memory_benchmark/fixtures/smoke/data/`，随源码与安装包分发，复用完全相同的原生 Adapter、HTTP Provider、`FrameworkAnswerReader`、`Evaluator`、Runner 与诊断报告代码。

| Benchmark | Variant | 对话数 | Session 数 | 题数 | 覆盖要点 |
|---|---|---:|---:|---:|---|
| `locomo` | `locomo10` | 2 | 3 (2 + 1) | 2 | 多隔离空间、跨 2 个 session、真实具名 speaker (`Caroline`/`Melanie`/`Alice`/`Bob`)、`f1` + `llm_judge` |
| `longmemeval` | `s_cleaned` | 5 | 6 | 5 | `single-session-user`、`knowledge-update`、`temporal-reasoning`、`single-session-preference`、`_abs` 拒答 |
| `beam` | `100k` | 1 | 2 | 2 | HF Arrow 格式、`->->` 尾标记清理、`information_extraction` + `event_ordering` 三档 `rubric` |
| `membench` | `0_10k` | 1 | 1 | 1 | Trajectory 4 文件格式、选项 `A/B/C/D`、`exact_match` |
| `halumem` | `medium` | 1 | 2 | 2 | 按 `after_session_id` 交错 `ingest->retrieve`、`key_memory_points` 注入 |
| **合计** | - | **10** | **14** | **12** | **默认配置下约 12 次 Answer + 13 次 JSON Judge（含 BEAM 4 条 rubric，MemBench 为 EM）+ 按 BEAM `event_ordering` 非空回答行数的逐对等价判断** |

手动对接真实外部 Memory Server 与真实 LLM 执行显式冒烟（需用户已配置 `.env` 密钥并明确决定发起 API 调用）：

```bash
uv run membridge run -b all --smoke -u http://127.0.0.1:8002 -w 2
```

- 正常退出判定：允许答案错误、合法空记忆 `""` 或可解析 `UNDECIDABLE`（终端 stderr 输出人工复核提示）；若发生 HTTP 协议错误、裁判输出无法解析（`judge_error_count > 0`）、BEAM 事件排序对齐失败（`event_ordering_error_count > 0`）或产物保存失败，CLI 返回非零退出码。
- 冒烟运行生成的 `manifest.json` 标记 `is_smoke=true`，汇总报告标记 `formal_eligible=false`，**禁止作为正式融合报告输入**。

## 4. 离线验证边界（未在本测试套中声称已验证的内容）

1. **真实付费外部 LLM API 准确率**：默认 `pytest` 测试不访问真实 OpenAI/第三方模型接口；真实模型调用仅在 [Mem0 OSS 参考接入](../integrations/mem0/README.md) 的 12 题固定 `--smoke` 中完成端到端链路验证（见 [Mem0 调研记录](research/mem0-integration.md)），未执行全量 9,307 题真实实验。
2. **其他外部真实 Memory Server（LightMem、MemoryOS、SimpleMem、AMem 等）**：协议边界已由本地 HTTP 服务与 [`examples/memory_server.py`](../examples/memory_server.py) 验证，Mem0 OSS 已通过真实容器 12 题 `--smoke` 链路检查；其余未接入记忆系统的真实容器行为与跨系统准确率对比均未运行。
3. **大规模长上下文与生产负载压测**：并发测试关注 `Barrier` 重叠、并发上限与因果隔离正确性，不做千并发吞吐压测；真实实验的 API 成本与延迟依赖用户环境与模型服务。
