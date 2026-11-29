# MemBridge

**面向 AI Agent 长期记忆系统的统一评测框架。**

[English](README.md) | 简体中文

MemBridge 让不同记忆系统在相同的评测数据、答题模型、提示词和评分规则下接受评测，以便比较记忆能力与运行效率。

被测系统只需作为 HTTP 服务实现记忆写入和检索接口；MemBridge 负责加载数据、调度请求、生成答案、评分和汇总报告。

- 支持 LoCoMo、LongMemEval、BEAM、MemBench 和 HaluMem。
- 支持独立基准评测及六类记忆能力融合评测。
- 支持会话级并发、分阶段执行、离线重答和重评。
- 内置 12 道题的冒烟测试，无需下载完整数据集。

## 工作原理

```mermaid
flowchart LR
    D[Benchmark data] --> M[MemBridge]
    M -->|POST /ingest| S[Memory Server]
    M -->|POST /retrieve| S
    S -->|formatted_memory| M
    M --> A[Answer LLM]
    A --> M
    M --> J[Evaluator / Judge LLM]
    J --> R[Reports]
```

记忆服务只接收历史会话和检索问题，不接收标准答案。答题模型使用返回的记忆文本作答，评测器再将预测答案与标准答案比较。不同基准可以采用各自的评分协议；同一基准下的系统比较应使用相同配置。

## 支持的评测基准

| Benchmark | 默认数据变体 | 题数 | 融合题数 | 评分方式 |
|---|---|---:|---:|---|
| LoCoMo | `locomo10` | 1,540 | 1,444 | 社区语义 Judge、Token F1 |
| LongMemEval | `s_cleaned` | 500 | 500 | LLM Judge（含拒答） |
| BEAM | `100k` | 400 | 280 | 逐条 rubric 评分；事件排序额外指标 |
| MemBench | `0_10k` | 3,400 | 1,600 | Exact Match |
| HaluMem | `medium` | 3,467 | 1,952 | QA 流式 LLM Judge |
| 合计 | | 9,307 | 5,776 | |

独立评测保留所选基准范围内的原生题型。LoCoMo 采用社区 Judge 协议（排除无标准答案的 category 5），F1 为词袋 Token F1；HaluMem 仅覆盖 Question Answering，不包含独立的记忆提取、更新及冲突检测评测。BEAM 逐条评分取均值，事件排序指标单独报告。具体上游协议、实现差异和适用范围见 [评测协议说明](docs/research/benchmark-protocols.md)。

## 快速开始

需要 Python 3.11+、[uv](https://docs.astral.sh/uv/) 和支持 OpenAI Chat Completions 的模型服务。

### 1. 克隆仓库并安装依赖

```bash
git clone https://github.com/zzp-elio/MemBridge.git
cd MemBridge
uv sync
```

### 2. 配置模型

复制 `.env.example` 为 `.env`，填写用于答题与裁判的大模型参数（兼容 OpenAI `/v1/chat/completions` 接口）。模型密钥通过环境变量或本地 `.env` 提供，实验配置快照会隐藏密钥：

```bash
cp .env.example .env
```

```bash
API_KEY=your_api_key_here
BASE_URL=https://api.openai.com/v1
MODEL_NAME=gpt-4o-mini
# 可选分角色覆盖：ANSWER_MODEL / JUDGE_MODEL 等
# 若被测 Memory Server 启用了 Bearer Token 鉴权，可配置：
# MEMORY_SERVER_TOKEN=
```

在零网络调用下检查脱敏后的有效配置快照（`api_key` 自动替换为 `***REDACTED***`）：

```bash
uv run membridge run -b beam --print-config
```

### 3. 运行冒烟测试

以下示例使用随仓库提供的内存参考服务，无需下载 Benchmark 数据。参考服务仅用于验证接口和流程，重启后数据丢失。冒烟测试会调用配置的 Answer 和 Judge 模型，可能产生 API 费用。

```bash
# 终端 1：启动内置零依赖参考 Memory Server
uv run python examples/memory_server.py --port 8000

# 终端 2：运行固定 5 基准 12 题冒烟套件（w=2 并发）
uv run membridge run \
  -b all \
  --smoke \
  -u http://127.0.0.1:8000 \
  --server-method reference-echo --server-version demo-v1 \
  -w 2 \
  --run-id smoke_demo_01
```

默认五基准冒烟包含 14 次写入、12 次检索、12 次 Answer 调用、13 次 JSON Judge 调用，以及 BEAM 事件排序的额外对齐调用（不含服务内部调用与重试）。输出位于 `outputs/smoke_demo_01__<benchmark>/` 和 `outputs/smoke_demo_01_aggregate.json`。冒烟结果仅用于检查流程，不能作为正式评测成绩。

## 接入自己的记忆系统

被测记忆服务（Method Server / Docker 容器）只需暴露以下两个标准 HTTP POST 端点，并统一采用 `Result[T]` JSON 响应结构：

### 1. 记忆写入端点 (`POST /ingest`)

以「单次会话（Session，包含该会话的多轮发言）」为标准粒度递交记忆。

- **请求实体 (`IngestRequest`)**：
  - `isolation_key` (`str`，必填)：数据隔离分区键（格式为 `{run_id}_{conversation_id}`），不同对话严格隔离，用于防止数据串扰；
  - `session` (`Session`，必填)：当前会话数据实体：
    - `session_id` (`str`)：当前会话唯一标识符（与 `isolation_key` 共同组成推荐幂等键 `(isolation_key, session_id)`，重复提交同一批次不得重复写入）；
    - `session_time` (`str | null`)：当前会话发生的时间锚点（如 `"2023-05-10 14:30:00"`，缺失为 `null`）；
    - `turns` (`list[Turn]`)：有序会话轮次列表：
      - `turn_id` (`str`)：单轮发言 ID；
      - `speaker` (`str`)：发言人标识。**常见取值**：
        1. **标准角色**（LongMemEval / BEAM / HaluMem / MemBench）：`"user"` 与 `"assistant"`；
        2. **真实角色姓名**（LoCoMo）：保留原始对话角色人名（如 `"Alice"`、`"Bob"`、`"Caroline"`）；
        *建议*：被测系统在抽取知识实体时，可直接以 `speaker` 作为主语或来源标签。
      - `turn_time` (`str | null`)：单轮发言具体时间戳（缺失时为 `null`）；
      - `content` (`str`)：发言文本内容（多模态视觉描述已标准化内联为文本描述）；

> **时间层级降级与即时可检索语义**：
> 优先使用 `turn.turn_time`；缺失时参考 `session.session_time`。`/ingest` 成功返回时，服务端必须保证本次写入的信息已经可以被后续检索请求使用。

**请求体 JSON 范例**：
```json
{
  "isolation_key": "locomo_run1_conv01",
  "session": {
    "session_id": "session_01",
    "session_time": "2023-05-10 14:30:00",
    "turns": [
      {
        "turn_id": "turn_01",
        "speaker": "Alice",
        "content": "Hi Bob, I just moved to Seattle yesterday!",
        "turn_time": "2023-05-10 14:30:05"
      },
      {
        "turn_id": "turn_02",
        "speaker": "Bob",
        "content": "Welcome to Seattle! How do you like the weather?",
        "turn_time": "2023-05-10 14:30:20"
      }
    ]
  }
}
```

- **响应实体 (`Result[None]`)**：
```json
{
  "code": 200,
  "message": "ok",
  "data": null,
  "latency_ms": 15.2
}
```

---

### 2. 记忆检索端点 (`POST /retrieve`)

根据考题文本和隔离键取回与问题相关的记忆，只返回纯文本 `formatted_memory`，不返回答案。

- **请求实体 (`RetrieveRequest`)**：
  - `isolation_key` (`str`，必填)：必须与写入时的数据隔离键严格一致；
  - `query` (`str`，必填)：需要被回答的问题文本；
  - `question_time` (`str | null`)：提问时间锚点（辅助记忆系统进行相对时间推理）。

**请求体 JSON 范例**：
```json
{
  "isolation_key": "locomo_run1_conv01",
  "query": "Where did Alice move recently?",
  "question_time": "2023-05-15"
}
```

- **响应实体 (`Result[RetrievePayload]`)**：
```json
{
  "code": 200,
  "message": "ok",
  "data": {
    "formatted_memory": "Alice moved to Seattle on 2023-05-10."
  },
  "latency_ms": 8.6
}
```

> **延迟统计**：
> - 响应体中的 `latency_ms` 为可选字段，代表 Memory Server 内部计算耗时；
> - 评测框架在客户端始终通过单调计时器 `time.perf_counter()` 自动测量端到端网络往返耗时（Wall-Clock Latency）；
> - 若服务端返回了 `latency_ms`，它与客户端往返耗时分开记录。缺字段保持 null，返回 0 就记 0，不会把客户端耗时抄进服务端字段。

### 服务端并发与持久化

- 同一 `isolation_key` 下的 Session 按原始顺序串行写入；HaluMem 在对应 Session 后检索，服务端不能提前暴露未来信息。
- `-w` / `--max-workers` 控制不同 Conversation 之间的并发数，默认 1。只有确认服务支持并发时才增加该值；并发可能影响延迟与吞吐量。
- 按 `isolation_key` 隔离存储，并确保重复提交同一 Session 不产生重复记忆。
- 若使用多进程服务，需保证各进程访问一致的记忆存储。具体 Web 框架、存储和连接池由接入方选择。
- 分阶段执行时，接入方负责保留已写入的记忆状态。

参考实现：[examples/memory_server.py](examples/memory_server.py)（最小内存回显协议参考）与 [integrations/mem0/README.md](integrations/mem0/README.md)（Mem0 OSS 2.0.4 + Qdrant 独立 Docker 参考接入；已通过 `gpt-4o-mini` / `text-embedding-3-small` 1536 维、`-w 2` 并发下的 5 基准 12 题端到端 `--smoke` 链路验证，仅用于链路校验，不代表全量数据集准确率）。详细时序见 [技术指南](docs/guide/pipeline-and-concurrency.md)。

## 下载评测数据

原始数据不纳入 Git 版本库，下载后放置在项目根目录的 `data/` 下（若仅先用 `--smoke` 验证接口连通性，可先跳过下载 `data/`）。

数据集仓库：[https://huggingface.co/datasets/BuptZZP/agentmemorybench-data](https://huggingface.co/datasets/BuptZZP/agentmemorybench-data)

```bash
pip install -U huggingface_hub
hf auth login

# 方式 A：按需下载单个基准（推荐先拉 LoCoMo 约 2.7 MB）
hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "locomo/**" --local-dir data
hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "longmemeval/**" --local-dir data
hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "BEAM/**" --local-dir data
hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "membench/**" --local-dir data
hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "halumem/**" --local-dir data

# 方式 B：拉取全套 5 基准数据集（约 5.6 GB）
# hf download BuptZZP/agentmemorybench-data --repo-type dataset --local-dir data
```

请在项目根目录运行（或用 `--project-root` 显式指向项目根），适配器按以下相对路径读取：

```text
data/locomo/locomo10.json
data/longmemeval/longmemeval_s_cleaned.json
data/longmemeval/longmemeval_m_cleaned.json
data/halumem/HaluMem-Medium.jsonl
data/halumem/HaluMem-Long.jsonl
data/BEAM/beam_dataset/100K
data/BEAM/beam_dataset/500K
data/BEAM/beam_dataset/1M
data/BEAM/beam_10M_dataset/10M
data/membench/Membenchdata/data2test/0-10k/
data/membench/Membenchdata/data2test/100k/
```

校验完整性：`cd data && shasum -a 256 -c checksums.sha256`。不要提交 `data/` 至 Git，各数据集保留其上游原始许可证。

## 使用场景

### 单基准完整评测

- **前置条件**：下载对应数据集到 `data/` 并启动记忆服务。如果结果需要参与正式融合评测，请填写 `--server-method` 与 `--server-version`。
- **并发与重跑**：按服务端能力调整 `-w`；重跑请使用新的 `--run-id`，或使用离线 `answer` / `eval`。

```bash
uv run membridge run \
  -b locomo \
  -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0 \
  -w 4 \
  --run-id mymem_locomo_v1
```

### 完整运行五个基准

- **执行规则**：按照 [`configs/suite.yaml`](configs/suite.yaml) 依次完整执行 `locomo`、`longmemeval`、`beam`、`membench`、`halumem`（**每次从头执行**），全部结束后自动聚合输出 `outputs/<run_id>_aggregate.json`。
- **成本提示**：正式全套件包含 **9,307** 道原生题（其中 **5,776** 道进入 6 类融合池），会产生大量 LLM 调用，建议先用 `--smoke` 检查接口和流程。

```bash
uv run membridge run \
  -b all \
  -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0 \
  -w 4 \
  --run-id mymem_suite_v1
```

### 分阶段执行

适用于记忆构建耗时很长、希望把入库与问答评测拆开执行的静态基准：

- **适用范围**：仅限静态基准（`locomo`、`longmemeval`、`beam`、`membench`）。
- **流式例外 (`halumem`)**：`halumem` 必须按 `after_session_id` 严格交错 `ingest -> retrieve`，**`ingest` 与 `query` 会在启动前直接报错拒绝**；请直接使用 `membridge run -b halumem ...`。
- **复用条件**：使用相同的 Run ID 和数据集，确保写入已完成且记忆服务保留对应数据。MemBridge 检查本地实验记录，服务端状态由接入方负责。
- **未完成写入显式恢复 (`ingest --resume`)**：仅适用于**未完成**的静态独立 `ingest`（已完成 `ingest`、已有 `query`/`answer`/`eval` 阶段、非 `ingest` 来源运行以及流式 `halumem` 均被拒绝）。需显式传入原 `--run-id` 且确保服务端已按 `(isolation_key, session_id)` 实现持久成功幂等、并完整保留先前的记忆与成功记录；框架会从头按原时序重发全部 Session（含已完成的 Conversation），由服务端跳过已处理批次。注意：服务端内部记忆写入与成功登记表之间通常非跨存储原子事务，失败批次不保证无部分写入副作用；若无法确认可安全重放，请更换新 `--run-id` 或先重置服务端状态。恢复阶段的耗时统计包含服务端去重返回耗时，不应直接视作冷启动全新写入性能。
- **声明继承与 URL 变更告警**：若 `query` 或 `ingest --resume` 省略 `--server-method` / `--server-version`，自动继承原 `ingest` 记录的服务声明；若显式传入与原值不一致的声明直接报错；若 `--server-url` 发生变化，客户端向 `stderr` 打印告警提示，由用户确认远端持久化状态一致。

```bash
# 阶段 1：仅向 Memory Server 写入静态会话历史（0 次 Answer/Judge LLM 调用）
uv run membridge ingest \
  -b beam \
  -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0 \
  -w 4 \
  --run-id mymem_beam_staged

# 若阶段 1 中途失败且确认服务端已启用持久 (isolation_key, session_id) 幂等，可显式从头重发恢复：
uv run membridge ingest \
  --resume \
  -b beam \
  -u http://127.0.0.1:8002 \
  -w 4 \
  --run-id mymem_beam_staged

# 阶段 2：复用同一 --run-id（自动继承 --server-method/--server-version）执行检索与答题
uv run membridge query \
  -b beam \
  -u http://127.0.0.1:8002 \
  -w 4 \
  --run-id mymem_beam_staged

# 阶段 3：离线评分并输出原生独立报告（0 次 Memory Server 调用）
uv run membridge eval \
  --run-dir outputs/mymem_beam_staged \
  -w 4
```

### 离线重答与重新评分

复用已落盘的 `formatted_memory` 重新调用 Answer 模型，或切换指标/Judge 模型离线重评（对静态实验和已跑完的 `halumem` 均有效，**零次访问 Memory Server**）。`eval` 会核对预测文件 `file_sha256`，若重跑了 `answer` 必须重新 `eval`，否则 `aggregate` 会拒绝陈旧分数：

```bash
# 基于 artifacts/answer_prompts.prediction.jsonl 中保存的记忆上下文离线重答
uv run membridge answer --run-dir outputs/mymem_beam_staged -w 4

# 基于更新后的 artifacts/method_predictions.jsonl 离线重评分
uv run membridge eval --run-dir outputs/mymem_beam_staged --metrics llm_judge -w 4
```

### 聚合已有实验结果

指定已经完成评测的五个独立实验目录（以下路径为示例，请替换为自己的实际目录）。聚合仅读取本地结果，不调用记忆服务或模型。

- **正式模式**（默认）：显式指定五个完整基准结果，使用 `configs/suite.yaml` 中的固定变体、题池与评分协议。各实验须采用一致的记忆系统声明和相容的模型配置，评分完整且对应当前答案；不接受冒烟、模拟或截断结果。
- **诊断模式（`--diagnostic`）**：允许检视单基准、smoke、mock 或部分失败运行（报告自动标为 `formal_eligible=false`、`provisional=true` 并列出 `diagnostic_reasons`）。

```bash
# 生成正式 6 类微平均融合报告
uv run membridge aggregate \
  --runs outputs/mymem_locomo outputs/mymem_longmemeval outputs/mymem_beam outputs/mymem_membench outputs/mymem_halumem \
  --output outputs/mymem_formal_fusion.json

# 生成非正式诊断视图（例如查看未跑全的冒烟/局部结果）
uv run membridge aggregate \
  --runs outputs/smoke_demo_01__locomo outputs/smoke_demo_01__beam \
  --diagnostic \
  --output outputs/smoke_diagnostic.json
```

### 小规模调试

可使用以下参数限制数据规模：`-c` / `--max-conversations`、`-q` / `--max-questions`（别名 `--max-questions-per-conversation`）、`--max-sessions`（别名 `--max-sessions-per-conversation`）与 `--max-turns`（别名 `--max-turns-per-session`）。一旦启用，运行目录会被标记 `dataset_was_truncated: true`、`formal_eligible: false`，**正式 `aggregate` 严禁录入**。

```bash
# 仅跑 1 条 LoCoMo 对话的前 2 题做零 API 本地排查
uv run membridge run \
  -b locomo \
  -c 1 -q 2 \
  -u http://127.0.0.1:8000 \
  --mock-llm \
  --metrics f1 \
  --run-id debug_subset_01
```

## 如何理解评测报告

独立报告按原生题型与指标统计。融合报告从五个固定基准中筛选映射到以下六类能力的题目，共 5,776 道。每道题权重相同，BEAM 使用整题 rubric 平均分，而非将每条 rubric 视为一道题。

| 能力 | 评测目标 | 代表性题型 |
| :--- | :--- | :--- |
| **事实回忆** | 把已经说过的内容准确说出来 | LoCoMo cat 4；LongMemEval 用户/助手事实；BEAM `information_extraction`；MemBench `simple`；HaluMem `Basic Fact Checking` |
| **多证据综合** | 综合分散在不同会话中的信息并推理 | LoCoMo cat 1；LongMemEval `multi-session`；BEAM `multi_session_reasoning`；MemBench `aggregative`/`comparative`；HaluMem multi-hop |
| **时间与顺序** | 用精确日期或相对先后顺序作答 | LoCoMo cat 2；LongMemEval `temporal-reasoning`；BEAM `temporal_reasoning` & `event_ordering` |
| **记忆更新** | 只回答更新后的当前有效事实 | LongMemEval、BEAM、MemBench、HaluMem 的动态更新题 |
| **拒答** | 明确识别未提及内容并礼貌拒答 | LongMemEval `_abs` 拒答；BEAM `abstention`；HaluMem `Memory Boundary` |
| **个性化** | 偏好已经明确提及，回答必须遵循 | LongMemEval `single-session-preference`；BEAM `preference_following` |

> **不进入融合 6 类（保留在原生独立报告中）**：LoCoMo cat 3 开放域常识、BEAM `contradiction_resolution`/`instruction_following`/`summarization`、MemBench `highlevel`/`highlevel_rec`/`noisy`/`post_processing`、HaluMem `Memory Conflict`/`Generalization & Application`。

分数和效率分别报告。无法裁决或评分失败的题目会影响评分覆盖率，含此类问题的结果不能作为正式融合成绩。完整配置及统计口径见 [实验与报告指南](docs/guide/experiments-and-reporting.md)。

## 实验产物

每次运行的全部产物固定写入独立的 `outputs/<run_id>/` 目录。为防误覆盖已有实验结果，`run` 与新建 `ingest` 遇到已占用非空目录会**直接拒绝写入**（仅 `query` 与显式 `ingest --resume` 复用并核验已有 `ingest` 目录）：

```text
outputs/<run_id>/
├── manifest.json                         # 数据集/题目 SHA-256、各阶段快照、脱敏配置
├── checkpoints/
│   └── conversation_status.json          # 按 Conversation 记录完成/失败状态
├── artifacts/
│   ├── public_questions.jsonl            # 公开题目、category 与 6 类 capability 标签
│   ├── evaluator_private_labels.jsonl    # 私有标准答案、BEAM rubric 与 HaluMem 关键记忆点
│   ├── answer_prompts.prediction.jsonl   # 保存的 formatted_memory 与实际答题 Prompt
│   ├── method_predictions.jsonl          # 逐题生成答案与 answer_llm_usage Token 消耗
│   └── answer_scores.<metric>.jsonl      # 逐题分值、verdict、rubric_results、event_ordering_metrics
├── summaries/
│   ├── summary.json                      # 写入/检索延迟与返回记忆 Token 等黑盒效率统计
│   ├── summary.<metric>.json             # 指标摘要、原生 category 分布与预测文件 SHA-256
│   └── native_report.<metric>.json       # 独立基准报告
└── logs/
    └── events.jsonl                      # 脱敏事件与失败日志
```

执行 `run -b all` 时，会在每个子基准生成 `outputs/<suite_run_id>__<benchmark>/`，并在顶层生成 `outputs/<suite_run_id>_aggregate.json`。

## 命令行参数完整参考 (CLI Reference)

| 子命令 (Subcommand) | 核心职责 | 是否访问 Memory Server |
| :--- | :--- | :--- |
| `run` *(缺省默认)* | 单基准或 `-b all` 五基准全流程（写入 -> 检索答题 -> 评分 -> 原生/融合报告） | 是 |
| `ingest` | 阶段一：仅向 Memory Server 写入静态对话历史（流式 `halumem` 禁用） | 是 |
| `query` | 阶段二：校验同源 `ingest` 指纹与完成状态后检索并生成回答（流式 `halumem` 禁用） | 是 |
| `answer` | 离线重答：基于已保存的 `formatted_memory` 重新调用 Answer LLM | 否 |
| `eval` | 阶段三：离线打分并输出 `native_report.<metric>.json`，记录实际 Judge 协议配置 | 否 |
| `aggregate` | 显式校对 5 基准题池、产物完整性与协议兼容性，输出 6 类微平均融合报告 | 否 |

### 1. 通用、数据与连接选项

| 参数 (Option) | 短选项 | 默认值 | 取值范围 / 示例 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| `--benchmark` | `-b` | `locomo` | `locomo`, `longmemeval`, `halumem`, `beam`, `membench`, `all` (`run`) | 目标评测基准或 `all`（五基准融合套件）。 |
| `--variant` | `-V` | profile 默认值 | `locomo10`, `s_cleaned`, `100k`, `0_10k`, `medium` | 单基准数据变体（禁止与 `-b all` 混用）。 |
| `--smoke` | - | `False` | 标志位 | 运行随代码打包的 5 基准 12 题固定原始冒烟数据，结果标记 `formal_eligible=false`。 |
| `--server-url` | `-u` | `http://127.0.0.1:8002` | `http://127.0.0.1:8002` | 被测 Memory Server 的 HTTP 根地址（`query` / `ingest --resume` 若变更向 `stderr` 发告警）。 |
| `--server-method` | - | `None`（`run`/`ingest` 记 `undeclared`；`query`/`ingest --resume` 继承） | 字符串（如 `mem0`） | 调用方声明的记忆系统名称；正式 `aggregate` 拒绝 `undeclared`。 |
| `--server-version` | - | `None`（`run`/`ingest` 记 `undeclared`；`query`/`ingest --resume` 继承） | 字符串（如 `v1.2`） | 调用方声明的记忆系统版本/配置标识；正式 `aggregate` 拒绝 `undeclared`。 |
| `--max-workers` | `-w` | `1` | 整数（如 `4`, `10`） | 会话级并发 Worker 数；完成一个 Conversation 立刻落盘并在结尾确定性排序。 |
| `--run-id` | - | 自动生成唯一 ID | 字符串（如 `exp_locomo_01`） | 实验 ID（产物位于 `outputs/{run_id}/`）。已有目录拒写；`query` 与 `ingest --resume` 必填。 |
| `--resume` | - | `False` | 标志位（仅限 `ingest`） | 按原实验身份从头重发未完成静态 `ingest` 的全部 Session（流式 `halumem` 禁用）。 |
| `--timeout-seconds` | - | `1800` | 正浮点数 | `/ingest` 与 `/retrieve` HTTP 读超时秒数。 |
| `--print-config` | - | `False` | 标志位 | 打印密钥脱敏后的有效配置 JSON 快照并退出。 |
| `--project-root` | - | `.` | 路径字符串 | 项目根目录路径。 |

### 2. 指标、离线复用与聚合选项

| 参数 (Option) | 适用子命令 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `--metrics` | `run`, `eval` | 各基准 profile 默认指标 | 逗号分隔指标（`f1`, `exact_match`, `llm_judge`）。 |
| `--mock-llm` | `run`, `query`, `answer` | `False` | 使用模拟 Answer 模型（Judge 仍按指标配置执行）（标记 `is_mock=true`，不可入正式聚合）。 |
| `--run-dir` | `answer`, `eval` | **必填** | 目标实验目录路径。 |
| `--runs` | `aggregate` | **必填** | 显式传入的待聚合单基准运行目录列表。 |
| `--diagnostic` | `aggregate` | `False` | 允许为不完整/`mock`/`smoke`/子集/不兼容运行生成标注 `provisional=true` 的诊断视图。 |
| `--output` | `aggregate` | `None` | 指定融合报告输出 JSON 文件路径。 |
| `-c`, `-q`, `--max-sessions`, `--max-turns` *(调试参数)* | `run`, `ingest`, `query` | `None` | 局部截断数据集（自动标记 `dataset_was_truncated=true`，严禁用于正式融合）。 |

## 开发与测试

```bash
uv sync --group dev
uv run pytest -q
```

默认测试使用本地 HTTP 和模拟模型，不访问外部模型 API。完整数据加载测试需要本地 `data/`。真实服务效果和全量分数需要单独实验验证。

- [系统架构](docs/architecture.md)
- [技术指南](docs/guide/README.md)
- [评测协议与已知差异](docs/research/benchmark-protocols.md)
- [测试说明](docs/testing.md)

## 许可证

见 [LICENSE](LICENSE)。各上游 Benchmark 数据和代码遵循其各自的许可证。
