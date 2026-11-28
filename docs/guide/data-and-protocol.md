# 数据模型与 HTTP 黑盒协议

## 1. 为什么要做数据适配与协议收敛？

长对话记忆论文各自有一套输入 JSON 结构、角色字段、多模态描述和隐式选项：有的把正确答案直接放在对话 turn 里（如 LongMemEval 的 `has_answer`），有的按树状或 Arrow 存放（MemBench / BEAM），有的需要每写一段对话立刻追问（HaluMem）。如果直接把原始格式塞给记忆系统，既存在**泄露标准答案**的风险，也会因接口耦合（如 `top_k`、`is_last_session`、`question_id`）让评测无法保持中立。

## 2. 统一领域实体与公私隔离

核心实体定义在 [`src/memory_benchmark/core/entities.py`](../../src/memory_benchmark/core/entities.py)，校验逻辑在 [`src/memory_benchmark/core/validators.py`](../../src/memory_benchmark/core/validators.py)：

- **`Dataset` -> `Conversation` -> `Session` -> `Turn` + `Question` / `GoldAnswerInfo`**
- **公私物理分离**：
  - 公开实体（`Session.to_dict()`、`Conversation.to_public_dict()`、`Question`）在落盘与发送前经过 `validate_no_private_keys()` 检查，禁止包含 `answer`、`gold`、`rubric`、`evidence`、`has_answer` 等字段。
  - 私有事实（`gold_answer`、BEAM `rubric`、HaluMem `key_memory_points`）只写入 `GoldAnswerInfo` 与 `evaluator_private_labels.jsonl`。
- **原生全量保留**：[`BenchmarkAdapter.load()`](../../src/memory_benchmark/benchmark_adapters/base.py) 不再以 `capability is None` 前置丢题；无法映射六类的题目（如 LoCoMo cat 3 开放域、MemBench `highlevel`/`noisy`、HaluMem `Memory Conflict`）保留在 `Dataset` 中供原生独立评测，并在 `dataset.metadata` 记录可映射/未映射题数；融合筛选统一延后至 `reporting/fusion.py`。

### 说话人与时间规则

- `speaker` 为纯字符串：LoCoMo 保留原始真实姓名（如 `"Caroline"`、`"Melanie"`），不伪装为 `"assistant"`；MemBench 等将源 `agent` 统一为 `"assistant"`；核心实体已移除冗余 `normalized_role`。
- `session_time` 与 `turn_time` 缺失允许为 `None`（序列化为 JSON `null`），框架不捏造缺失时间或时区；服务端应遵循「有 `turn_time` 优先，否则参考 `session_time`」的层级语义。
- LoCoMo 图像 caption 内联到对话文本（`[Image: ...]`），HTTP `/ingest` 不传输图像对象或 `metadata`。

## 3. HTTP 黑盒契约与严谨白名单

[`HttpMemoryProvider`](../../src/memory_benchmark/core/provider_protocol.py) 仅暴露 `ingest` 与 `retrieve` 两个接口，并在 `to_dict()` 采用显式字段白名单序列化：

- `POST /ingest`：只发送 `isolation_key` 与 `session{session_id, session_time, turns[{turn_id, speaker, content, turn_time}]}`。不发送 `is_last_session`、`idempotency_key`（HTTP Header/Body）或任何 `metadata`；幂等语义约定由 `(isolation_key, session_id)` 共同标识。
- `POST /retrieve`：只发送 `isolation_key`、`query`、`question_time`。不发送 `top_k`、`question_id`、选择题选项或私有上下文。
- 响应契约 `Result[T]`：
  - `/retrieve` 要求 `data` 为字典且 `data["formatted_memory"]` 为 `str`：空字符串 `""` 代表合法空记忆；缺失该键或类型非 `str` 统一判为 `code=502` 协议错误。
  - `latency_ms` 仅采信服务端显式返回值（保留 `0.0`，缺失保留 `None`），绝不用客户端 wall-clock 耗时回填服务端字段。
- **读写差异化重试（`max_retries`）**：
  - `/retrieve`（只读幂等）在 `TimeoutError`、`429`、`502/503/504` 等歧义瞬态故障时重试；
  - `/ingest`（状态写入）默认 `retry_on_ambiguous_result=False`，仅对确认未送达或明确限流的 `ConnectionRefusedError` / `429` / `503` 重试，**绝不在 `TimeoutError`/`500`/`502`/`504` 时盲目重发写入请求**，避免对非幂等或半提交服务造成重复写入。
