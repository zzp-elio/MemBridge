# MemBridge

> **面向 AI Agent 长期记忆系统的标准化 C/S 评测中间层与网关**
>
> [English](README.md) | [简体中文](README_zh.md)

评测端统一答题和打分，记忆系统只交回记忆。这样比较的是记忆本身，而不是各家论文自己的答题模型、提示词和指标。

评测中间层与被测记忆系统采用 **C/S 微服务解耦架构**：
评测端作为客户端只负责发送评测流量（调度 Ingest、Retrieve 并统一答题打分），被测记忆系统作为独立 HTTP Server 运行（实现 `/ingest` 与 `/retrieve` 两个核心端点）。

---

## 系统整体架构 (System Architecture)

![MemBridge 整体架构图](assets/architecture.png)

系统在逻辑上划分为三个彻底解耦的层次：

1. **评测基准数据层 (Data & Benchmark Layer)**：覆盖 LoCoMo、LongMemEval、BEAM、MemBench 与 HaluMem 五大长对话评测基准。通过适配器统一加载为 `Conversation`、`Session`、`Turn` 与 `Question` 标准实体，**完整保留原生评测有效题型**（不再在加载阶段因未映射 6 类而丢题），同时标注 `UnifiedCapability` 供跨基准融合统计。
2. **MemBridge 评测中间层 (Evaluation Middleware)**：作为评测主控客户端，调度会话级并发写入与检索（静态按 Conversation 先入库再检索，HaluMem 按 `after_session_id` 流式交错）。检索得到的 `formatted_memory` 安全注入各自 Benchmark 专属 Prompt 模板调用 Answer LLM 作答，经由标准评测器（`ExactMatch` / `F1` / `LLMJudge`）打分，并输出**双模式报告**（独立原生报告 + 全题池 6 类微平均融合报告）。
3. **独立 Memory Server 被测服务层 (Isolated Memory Service)**：被测记忆系统作为独立 HTTP 微服务或 Docker 容器运行。评测端视其为**完全黑盒**，仅通过 `POST /ingest`（会话级写入）与 `POST /retrieve`（问题级检索）两个标准端点通信。记忆系统内部采用何种存储与演化策略，评测端均不作任何假设与侵入。

---

## 双模式评测与 6 类融合体系

MemBridge 将**独立原生评测**与**跨基准融合对比**物理分离：

- **独立原生评测模式**（`reporting/native.py`）：严格按核实后的上游口径保留全部有效原生题型与官方指标（LoCoMo 保留 1–4 类并排除无标注 category 5；BEAM 采用逐条 `rubric` 均值 0/0.5/1.0 并单独输出 `event_ordering` 对齐 P/R/F1 与 Kendall $\tau_{\text{norm}}$；MemBench 覆盖 11 类 `ExactMatch`；LongMemEval 含 `_abs` 拒答、`task_averaged_score` 与 `abstention_accuracy`；HaluMem 声明为 QA 流式协议）。**独立报告不再输出六大能力分数或 6 类汇总**，仅呈现原生 category、官方指标与黑盒效率指标（逐题 `capability` 标签随 `public_questions.jsonl` 与 `answer_scores.<metric>.jsonl` 保留）。
- **6 类能力融合模式**（`configs/suite.yaml` + `reporting/fusion.py`）：显式聚合适配固定融合套件（默认 5 基准共 **9,307** 道原生题 / **5,776** 道映射题）的完整、兼容结果，按 `capability` 过滤入池（每题等权 1 票，BEAM 以整题均值入池不按 rubric 条数加权），校对全套产物文件、磁盘预测 SHA-256、题目身份指纹及 `0..1` 尺度，以**全题池逐题等权 (`micro_average`)** 计算总分与六维能力分。正式聚合严格拒绝 `smoke`、`mock`、截断子集、`undeclared` 服务声明、未重评陈旧分数及协议不兼容输入。

| 类型 | 做对时该回答什么 | 收进来的代表性原题 |
| :--- | :--- | :--- |
| **事实回忆** | 把已经说过的内容准确说出来 | LoCoMo cat 4；LongMemEval 用户/助手事实；BEAM `information_extraction`；MemBench `simple`；HaluMem `Basic Fact Checking` |
| **多证据综合** | 把好几处分散说过的内容拼接推理 | LoCoMo cat 1；LongMemEval `multi-session`；BEAM `multi_session_reasoning`；MemBench `aggregative`/`comparative`；HaluMem multi-hop |
| **时间与顺序** | 用精确日期或相对先后顺序作答 | LoCoMo cat 2；LongMemEval `temporal-reasoning`；BEAM `temporal_reasoning` & `event_ordering` |
| **记忆更新** | 只回答更新后的当前有效事实 | LongMemEval、BEAM、MemBench、HaluMem 的动态更新题 |
| **拒答** | 明确识别未提及内容并礼貌拒答 | LongMemEval `_abs` 拒答；BEAM `abstention`；HaluMem `Memory Boundary` |
| **个性化** | 偏好已经明确提及，回答必须遵循 | LongMemEval `single-session-preference`；BEAM `preference_following` |

> **不进入融合 6 类（保留在原生独立报告中）**：LoCoMo cat 3 开放域常识、BEAM `contradiction_resolution`/`instruction_following`/`summarization`、MemBench `highlevel`/`noisy`/`post_processing`、HaluMem `Memory Conflict`/`Generalization & Application`。

**统一评测裁决矩阵**：
评测端提供三个通用评测器：**字符串精确匹配 (`ExactMatch`)**、**Token 级重叠度 (`F1`)** 以及 Pydantic 双模式 **`LLMJudge` 裁判**（二元模式物理禁用 `PARTIAL`；BEAM 启用逐条 `rubric` 均值 0/0.5/1.0 并独立报告 `event_ordering` 对齐 P/R/F1 与 Kendall $\tau_{\text{norm}}$）。遇到缺失证据或时间锚点不足时输出 `UNDECIDABLE` 路由转人工复核，从可判均分分子分母排除并标为 `provisional=true`。

---

## 目录结构与关键模块职责

```text
├── configs/
│   ├── application.yaml                # 全局 LLM 与共享基线默认配置
│   ├── suite.yaml                      # 五基准 6 类融合套件固定契约
│   └── benchmarks/                     # 单基准专属 profile（variant / streaming / metrics / prompts）
│       ├── locomo.yaml
│       ├── longmemeval.yaml
│       ├── beam.yaml
│       ├── membench.yaml
│       └── halumem.yaml
├── examples/
│   └── memory_server.py                # 零依赖参考 HTTP 记忆服务（仅用于接口联通验证）
├── docs/
│   ├── guide/README.md                 # 面向人类的实现与原理指南
│   ├── research/benchmark-protocols.md # 上游源码核实、差异与范围记录
│   └── testing.md                      # 测试矩阵、固定冒烟包与离线边界说明
├── src/memory_benchmark/               # 评测中间层核心源码
│   ├── benchmark_adapters/             # 五大基准原生适配器（保留未映射题目并校验时序锚点）
│   ├── core/                           # 领域实体、严格白名单协议 (provider_protocol.py)、配置加载
│   ├── fixtures/smoke/                 # 随代码打包的 5 基准 12 题极小原始格式 smoke fixture
│   ├── readers/                        # 统一 FrameworkAnswerReader 与显式上下文长度超限报错
│   ├── evaluators/                     # ExactMatch / Token F1 / 双模式 LLM-Judge
│   ├── runners/                        # 增量即时持久化预测 (prediction.py) 与离线评分 (evaluation.py)
│   ├── reporting/                      # 原生报告 (native.py) 与 6 类融合聚合 (fusion.py)
│   ├── storage/                        # 原子 JSON/JSONL、文件 SHA-256 与目录布局
│   ├── utils/                          # 线程安全运行日志
│   └── __main__.py                     # CLI 入口 (run / ingest / query / answer / eval / aggregate)
├── tests/                              # 离线契约、Barrier 并发、固定冒烟与融合统计回归测试
├── pyproject.toml                      # 项目元数据与依赖清单
├── uv.lock                             # 确定性依赖锁文件
├── .env.example                        # 环境变量模板 (API_KEY / BASE_URL / MODEL_NAME)
└── .gitignore                          # 严格白名单过滤规则
```

### 关键目录与模块职责

- [`configs/application.yaml`](configs/application.yaml) 与 [`configs/suite.yaml`](configs/suite.yaml)：配合 [`configs/benchmarks/`](configs/benchmarks/locomo.yaml) 管理全局基线、单基准 Prompt 与 6 类融合主指标。
- [`src/memory_benchmark/benchmark_adapters/`](src/memory_benchmark/benchmark_adapters/)：原生数据适配层，保留全部官方有效题并隔离 `GoldAnswerInfo`。
- [`src/memory_benchmark/core/`](src/memory_benchmark/core/)：封装 `Result[T]`、白名单 HTTP 客户端 [`HttpMemoryProvider`](src/memory_benchmark/core/provider_protocol.py)（读写分离重试）、6 类映射与脱敏配置快照。
- [`src/memory_benchmark/readers/`](src/memory_benchmark/readers/)：统一 `FrameworkAnswerReader`，支持 `max_context_tokens` 超限明确失败而不静默截断。
- [`src/memory_benchmark/evaluators/`](src/memory_benchmark/evaluators/)：提供 `ExactMatch`、`F1` 与双模式 `LLMJudgeEvaluator`。
- [`src/memory_benchmark/runners/`](src/memory_benchmark/runners/)：负责 Conversation 级并发、单对话完成即时写入防中断丢失、单任务故障隔离、静态 `query` 复用校验及离线 `answer`/`eval`。
- [`src/memory_benchmark/reporting/`](src/memory_benchmark/reporting/)：生成独立原生报告（[`native.py`](src/memory_benchmark/reporting/native.py)）与 6 类微平均融合聚合报告（[`fusion.py`](src/memory_benchmark/reporting/fusion.py)）。

更多细节见 [技术指南](docs/guide/README.md)、[上游协议审计](docs/research/benchmark-protocols.md) 与 [测试指南](docs/testing.md)。

---

## 记忆系统对接协议与接口实体规范 (C/S API Specification)

被测记忆服务（Method Server / Docker 容器）只需暴露以下两个标准 HTTP POST 端点，并统一采用 `Result[T]` JSON 信封响应：

### 1. 记忆写入端点 (`POST /ingest`)

以「单次会话（Session，包含该会话的多轮发言）」为标准粒度递交记忆。

- **请求实体 (`IngestRequest`)**：
  - `isolation_key` (`str`，必填)：数据隔离分区键（格式为 `{run_id}_{conversation_id}`），不同对话严格隔离，杜绝数据串扰；
  - `session` (`Session`，必填)：当前会话数据实体：
    - `session_id` (`str`)：当前会话唯一标识符（与 `isolation_key` 共同组成推荐幂等键 `(isolation_key, session_id)`，重复提交同一批次不得重复写入）；
    - `session_time` (`str | null`)：当前会话发生的时间锚点（如 `"2023-05-10 14:30:00"`，缺失为 `null`）；
    - `turns` (`list[Turn]`)：有序会话轮次列表：
      - `turn_id` (`str`)：单轮发言 ID；
      - `speaker` (`str`)：发言人标识。**取值有两种谱系**：
        1. **标准角色**（LongMemEval / BEAM / HaluMem / MemBench）：`"user"` 与 `"assistant"`；
        2. **真实角色姓名**（LoCoMo）：保留原始对话角色人名（如 `"Alice"`、`"Bob"`、`"Caroline"`）；
        *建议*：被测系统在抽取知识实体时，可直接以 `speaker` 作为主语或来源标签。
      - `turn_time` (`str | null`)：单轮发言具体时间戳（缺失时为 `null`）；
      - `content` (`str`)：发言文本内容（多模态视觉描述已标准化内联为文本描述）；

> **时间层级降级与即时可检索语义**：
> 记忆系统在构建带时间戳的记忆时，推荐采用分层继承规则：**优先使用 `turn.turn_time`；若为 `null`，则参考会话级的 `session.session_time`**。同时，`/ingest` 成功返回即表示当期信息已可供后续检索，框架不再发送 `is_last_session`。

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

> **双轨延迟度量说明（Dual Latency Tracking）**：
> - 响应体中的 `latency_ms` 为可选字段，代表 Memory Server 内部计算耗时；
> - 评测框架在客户端始终通过高精度物理时钟 `time.perf_counter()` 自动测量端到端网络往返耗时（Wall-Clock Latency）；
> - 若服务端返回了 `latency_ms`，它与客户端往返耗时分开记录。缺字段保持 null，返回 0 就记 0，不会把客户端耗时抄进服务端字段。

---

## 服务端多线程并发要求与处理指南 (Server-Side Concurrency)

评测框架客户端支持通过 `-w` / `--max-workers` 开启高并发评测（如 `-w 10`）。由于多线程是在客户端并发向外部 Memory Server 发起 HTTP 请求，**服务端必须具备相应的并发支撑与数据安全设计**：

```mermaid
flowchart LR
    subgraph Client["评测端 Client (并发 Workers)"]
        W1["Worker 1 (对话 1)"]
        W2["Worker 2 (对话 2)"]
    end
    subgraph Server["外部 Memory Server"]
        ASGI["ASGI 异步网关 (Uvicorn / Gunicorn)"]
        POOL["DB / 向量库连接池"]
        LOCK["按 isolation_key 隔离存储<br/>(会话间并发，会话内严格保序)"]
    end
    W1 -->|"POST /ingest (Key 1)"| ASGI
    W2 -->|"POST /ingest (Key 2)"| ASGI
    ASGI --> POOL
    POOL --> LOCK
```

### 1. 同一会话下的 Session 严格顺序传递保证（In-Order Delivery）
同一个 `isolation_key`（即同一段长对话）下的所有 Session，评测端**严格按时间升序串行、同步递交**：
- 只有当前一个 Session 的 HTTP 响应成功返回（`200 OK`）后，评测端才会发出下一个 Session 的写入请求；
- 多线程并发（`-w`）**仅作用于不同 Conversation 之间**，绝不在同一个 Conversation 内部乱序并发，彻底杜绝因并发导致的记忆时序因果倒置。

### 2. 严格基于 `isolation_key` 隔离存储（杜绝跨对话脏写）
并发 Worker 是以独立 Conversation 为调度粒度的。打到服务端的每个请求携带全局唯一的 `isolation_key`（例如 `run01_conv_1` 与 `run01_conv_2`）。
- **服务端红线**：严禁在全局单例变量中追加写入记忆，必须将 `isolation_key` 作为数据库/向量集合的分区主键（Partition Key / Namespace / Collection）；
- 保证多线程同时发起 Ingest 时，Conversation 1 的事实绝不会写入 Conversation 2 的记忆库。

### 3. 生产级 ASGI Web 容器部署
- 避免使用单进程单线程的开发服务器；
- 推荐使用 FastAPI 搭配生产级多 Worker ASGI 容器：
  ```bash
  uvicorn server:app --host 0.0.0.0 --port 8002 --workers 4
  ```

### 4. 数据库与向量库连接池配置
- 如果 Memory Server 底层使用了 PostgreSQL、MySQL、Qdrant 或 Milvus，数据库连接池上限（`pool_size` 与 `max_overflow`）必须大于或等于评测端的 `--max-workers` 线程数；
- 避免连接池排空导致请求阻塞超时（`QueuePool limit exceeded`）。

### 5. 评测端默认保护机制
- **默认单线程安全模式**：如果不显式传 `-w`，评测框架**默认使用 `--max-workers 1`（单线程串行模式）**；
- 任何轻量级、单线程、甚至本地写文件的初级 Memory Demo 都能 100% 稳定运行，不会因并发导致崩溃；只有确认服务端支持并发时才建议调大 `-w`。

---

## 运行

评测中间层与被测记忆系统采用 **C/S 微服务解耦架构**：
评测端只负责发送评测流量（调度 Ingest、Retrieve 并打分），被测记忆系统作为独立 HTTP Server 运行（实现 `/ingest` 与 `/retrieve`）。

### 1. 安装 uv 与初始化依赖

```bash
# 安装 uv（如尚未安装，macOS / Linux）
curl -LsSf https://astral.sh/uv/install.sh | sh

# 安装运行依赖（已默认包含 BEAM Parquet/Arrow 所需的 datasets）
uv sync

# 如需运行本地离线自动化测试，请同步 dev 分组（含 pytest）
uv sync --group dev
```

### 2. 配置 `.env` 与检查有效配置

复制 `.env.example` 为 `.env`，填写用于答题与裁判的大模型参数（兼容 OpenAI `/v1/chat/completions` 接口）。密钥仅保存在环境变量/本地 `.env` 中，绝不会写入 `manifest.json`、摘要报告或日志：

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

### 3. 下载 Benchmark 数据集（全量正式评测用）

原始数据不纳入 Git 版本库，下载后放置在项目根目录的 `data/` 下（若仅先用 `--smoke` 验证接口连通性，可先跳过下载 `data/`）。

数据集仓库：[https://huggingface.co/datasets/BuptZZP/agentmemorybench-data](https://huggingface.co/datasets/BuptZZP/agentmemorybench-data)

```bash
pip install -U huggingface_hub
hf auth login

# 方式 A：按需极速拉取单个基准（推荐先拉 LoCoMo 约 2.7 MB）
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

校验完整性：`cd data && shasum -a 256 -c checksums.sha256`。切勿提交 `data/` 至 Git，各数据集保留其上游原始许可证。

---

### 4. 实验产物目录 (`outputs/<run_id>/`)

每次运行的全部产物固定写入独立的 `outputs/<run_id>/` 目录。为防误覆盖已有实验结果，`run` 与 `ingest` 遇到已占用非空目录会**直接拒绝写入**（仅 `query` 显式复用已有 `ingest` 目录）：

```text
outputs/<run_id>/
├── manifest.json                         # 数据集/题目 SHA-256、各阶段快照、脱敏配置协议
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
│   └── native_report.<metric>.json       # 独立原生报告（不含 6 类汇总）
└── logs/
    └── events.jsonl                      # 脱敏事件与失败日志
```

执行 `run -b all` 时，会在每个子基准生成 `outputs/<suite_run_id>__<benchmark>/`，并在顶层生成 `outputs/<suite_run_id>_aggregate.json`。

---

### 5. 面向真实使用流程的完整场景

#### 场景 1：五基准 12 题固定冒烟（连通性与协议探活）

- **前置条件**：已启动实现 `/ingest` 与 `/retrieve` 的 Memory Server（下例使用零依赖 [`examples/memory_server.py`](examples/memory_server.py)），且 `.env` 中已填入有效大模型密钥。
- **预期外部调用与成本**：加载随代码打包的 [`src/memory_benchmark/fixtures/smoke/`](src/memory_benchmark/fixtures/smoke/data/locomo/locomo10.json)（10 个对话、12 题），共发起 **14 次 `/ingest`、12 次 `/retrieve`、12 次 Answer LLM、13 次 JSON 模式 Judge**（含 LoCoMo 2 题、LongMemEval 5 题、BEAM 2 题共 4 条 rubric、HaluMem 2 题；MemBench 走 `exact_match`），另按 BEAM `event_ordering` 非空回答行数发起等价判断调用（每行最多 2 次非 JSON 对齐请求）。
- **注意**：`smoke` 结果自动标记 `is_smoke=true`、`formal_eligible=false`，不得进入正式融合统计；另请注意 [`examples/memory_server.py`](examples/memory_server.py) 为纯内存实现（重启后不持久化数据）。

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

产物位于 `outputs/smoke_demo_01__locomo/summaries/native_report.f1.json`（及 `__longmemeval`、`__beam`、`__membench`、`__halumem`）和 `outputs/smoke_demo_01_aggregate.json`。

#### 场景 2：单基准全量正式评测

- **前置条件**：对应真实数据集已在 `data/` 就绪；Memory Server 已启动；必须显式提供非 `undeclared` 的 `--server-method` 与 `--server-version`（后续进入正式 `aggregate` 时强制检查）。
- **并发与重跑提示**：`-w` 越大总耗时越短，但高并发对服务端的竞争会体现在延迟统计中；若重跑需更换 `--run-id`，或改用场景 5 的离线 `answer`/`eval`。

```bash
uv run membridge run \
  -b locomo \
  -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0 \
  -w 4 \
  --run-id mymem_locomo_v1
```

#### 场景 3：一键顺序评测全套件五基准（`run -b all`）

- **执行规则**：按照 [`configs/suite.yaml`](configs/suite.yaml) 依次完整执行 `locomo`、`longmemeval`、`beam`、`membench`、`halumem`（**从不跳过或猜测复用历史运行**），全部结束后自动聚合输出 `outputs/<run_id>_aggregate.json`。
- **成本提示**：正式全套件包含 **9,307** 道原生题（其中 **5,776** 道进入 6 类融合池），会产生成千上万次 LLM 调用，请先通过 `--smoke` 确认连通性与格式完全正确。

```bash
uv run membridge run \
  -b all \
  -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0 \
  -w 4 \
  --run-id mymem_suite_v1
```

#### 场景 4：静态基准分阶段执行（`ingest` -> `query` -> `eval`）

适用于记忆构建耗时很长、希望把入库与问答评测拆开执行的静态基准：

- **适用范围**：仅限静态基准（`locomo`、`longmemeval`、`beam`、`membench`）。
- **流式例外 (`halumem`)**：`halumem` 必须按 `after_session_id` 严格交错 `ingest -> retrieve`，**`ingest` 与 `query` 会在启动前直接报错拒绝**；请直接使用 `membridge run -b halumem ...`。
- **责任边界与核验**：执行 `query` 时 MemBridge 会核验同目录下 `ingest` 阶段 `manifest.json`、`checkpoints/conversation_status.json`、`provider_method`、覆盖 Session/Turn 内容与时间及 Question/options 的 `dataset_sha256` 和 `question_set_sha256`；**保证远程 Memory Server 在 `ingest` 到 `query` 期间持续运行并持久化数据属于用户与服务端责任**（客户端不做状态探测或自动恢复）。
- **声明继承与 URL 变更告警**：若 `query` 省略 `--server-method` / `--server-version`，自动继承 `ingest` 记录的服务声明；若显式传入与 `ingest` 不一致的值直接报错；若 `--server-url` 与 `ingest` 时不同，客户端会向 `stderr` 打印告警提示但不强行阻断。

```bash
# 阶段 1：仅向 Memory Server 写入静态会话历史（0 次 Answer/Judge LLM 调用）
uv run membridge ingest \
  -b beam \
  -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0 \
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

#### 场景 5：离线重答（`answer`）与离线重评（`eval`）

复用已落盘的 `formatted_memory` 重新调 Answer 模型，或切换指标/Judge 模型离线重评（对静态实验和已跑完的 `halumem` 均有效，**零次访问 Memory Server**）。`eval` 会核对预测文件 `file_sha256`，若重跑了 `answer` 必须重新 `eval`，否则 `aggregate` 会拒绝陈旧分数：

```bash
# 基于 artifacts/answer_prompts.prediction.jsonl 中保存的记忆上下文离线重答
uv run membridge answer --run-dir outputs/mymem_beam_staged -w 4

# 基于更新后的 artifacts/method_predictions.jsonl 离线重评分
uv run membridge eval --run-dir outputs/mymem_beam_staged --metrics llm_judge -w 4
```

#### 场景 6：显式融合聚合（正式 `aggregate` vs 诊断 `--diagnostic`）

显式传入已完成的单基准运行目录，生成 6 类微平均报告：

- **正式模式**（默认）：要求精确覆盖 [`configs/suite.yaml`](configs/suite.yaml) 的 5 套官方题池（`locomo` 1540/1444、`longmemeval` 500/500、`beam` 400/280、`membench` 3400/1600、`halumem` 3467/1952），全产物无缺失无重题且与 `public_questions.jsonl` 重算 `question_set_sha256` 及磁盘 `method_predictions.jsonl` SHA-256 一致，零缺失/零 `UNDECIDABLE`/零 `JUDGE_ERROR`，具备明确的非 `undeclared` `--server-method`/`--server-version`，且 5 跑的有效 Answer/Judge/server 语义配置完全一致。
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

#### 场景 7：内部隐藏调试/子集截断参数（仅限本地排查）

CLI 内置了一组隐藏调试参数（`argparse.SUPPRESS`）：`-c` / `--max-conversations`、`-q` / `--max-questions`（别名 `--max-questions-per-conversation`）、`--max-sessions`（别名 `--max-sessions-per-conversation`）与 `--max-turns`（别名 `--max-turns-per-session`）。一旦启用，运行目录会被标记 `dataset_was_truncated: true`、`formal_eligible: false`，**正式 `aggregate` 严禁录入**。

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

---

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
| `--server-url` | `-u` | `http://127.0.0.1:8002` | `http://127.0.0.1:8002` | 被测 Memory Server 的 HTTP 根地址（`query` 若变更向 `stderr` 发告警）。 |
| `--server-method` | - | `None`（`run`/`ingest` 记 `undeclared`；`query` 继承前值） | 字符串（如 `mem0`） | 调用方声明的记忆系统名称；正式 `aggregate` 拒绝 `undeclared`。 |
| `--server-version` | - | `None`（`run`/`ingest` 记 `undeclared`；`query` 继承前值） | 字符串（如 `v1.2`） | 调用方声明的记忆系统版本/配置标识；正式 `aggregate` 拒绝 `undeclared`。 |
| `--max-workers` | `-w` | `1` | 整数（如 `4`, `10`） | 会话级并发 Worker 数；完成一个 Conversation 立刻落盘并在结尾确定性排序。 |
| `--run-id` | - | 自动生成唯一 ID | 字符串（如 `exp_locomo_01`） | 实验 ID（产物位于 `outputs/{run_id}/`）。已有目录拒写；`query` 必填。 |
| `--timeout-seconds` | - | `1800` | 正浮点数 | `/ingest` 与 `/retrieve` HTTP 读超时秒数。 |
| `--print-config` | - | `False` | 标志位 | 打印密钥脱敏后的有效配置 JSON 快照并退出。 |
| `--project-root` | - | `.` | 路径字符串 | 项目根目录路径。 |

### 2. 指标、离线复用与聚合选项

| 参数 (Option) | 适用子命令 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `--metrics` | `run`, `eval` | 各基准 profile 默认指标 | 逗号分隔指标（`f1`, `exact_match`, `llm_judge`）。 |
| `--mock-llm` | `run`, `query`, `answer` | `False` | 离线确定性 `FakeAnswerLLMClient`（标记 `is_mock=true`，不可入正式聚合）。 |
| `--run-dir` | `answer`, `eval` | **必填** | 目标实验目录路径。 |
| `--runs` | `aggregate` | **必填** | 显式传入的待聚合单基准运行目录列表。 |
| `--diagnostic` | `aggregate` | `False` | 允许为不完整/`mock`/`smoke`/子集/不兼容运行生成标注 `provisional=true` 的诊断视图。 |
| `--output` | `aggregate` | `None` | 指定融合报告输出 JSON 文件路径。 |
| `-c`, `-q`, `--max-sessions`, `--max-turns` *(隐藏调试参数)* | `run`, `ingest`, `query` | `None` | 局部截断数据集（自动标记 `dataset_was_truncated=true`，严禁用于正式融合）。 |
