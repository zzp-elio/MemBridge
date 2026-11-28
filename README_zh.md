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

- **独立原生评测模式**（`reporting/native.py`）：遵循经源码与数据核实的官方口径与原生 category（例如 LoCoMo 保留 1–4 类并排除无标注的 category 5 对抗题，BEAM 采用三档 `rubric` 0/0.5/1.0，MemBench 采用选择题 `ExactMatch`，LongMemEval 保留 `_abs` 拒答并输出 `task_averaged_score`，HaluMem 仅声明覆盖 QA 流式评测任务）。无法映射 6 类的题目保留在原生报告中。
- **6 类能力融合模式**（`configs/suite.yaml` + `reporting/fusion.py`）：通过 `aggregate` 显式汇合 5 个完整单基准运行，筛选映射入 6 类的题池，校验证照复合键 `(benchmark, variant, question_id)` 无重复与协议兼容，按**全题池逐题等权 (micro average)** 计算总分与六维能力分（不用 5 套数据集均值做宏平均）。正式聚合严格拒绝 `smoke`、`mock`、截断子集、未完成或协议/版本不兼容输入。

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
评测端提供三个通用评测器：**字符串精确匹配 (`ExactMatch`)**、**Token 级重叠度 (`F1`)** 以及 Pydantic 双模式 **`LLMJudge` 裁判**（二元模式物理禁用 `PARTIAL`；BEAM 量规模式开放 `CORRECT=1.0`/`PARTIAL=0.5`/`WRONG=0.0`）。遇到缺失证据或时间锚点不足时输出 `UNDECIDABLE` 路由转人工复核，从可判均分分子分母排除并标为 `provisional=true`。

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

### 1. 安装 uv 与依赖初始化

推荐使用现代 Python 极速包管理工具 [uv](https://docs.astral.sh/uv/) 初始化环境：

```bash
# 1. 安装 uv (如未安装)
# macOS / Linux:
curl -LsSf https://astral.sh/uv/install.sh | sh
# 或使用 Homebrew:
# brew install uv

# 2. 一键创建虚拟环境并锁定安装依赖
uv sync
```

### 2. 配置环境变量

复制 `.env.example` 为 `.env`，配置用于答题和裁判的大模型参数：

```bash
cp .env.example .env
```

在 `.env` 中填写以下变量（兼容任何提供 OpenAI `/v1/chat/completions` 接口的模型服务或中转地址）：

```bash
API_KEY=your_api_key_here
BASE_URL=https://api.openai.com/v1
MODEL_NAME=gpt-4o-mini
```

### 3. Benchmark 数据集

原始评测数据不在这个 Git 仓库里。请下载到项目根目录的 `data/`。

数据集仓库：[https://huggingface.co/datasets/BuptZZP/agentmemorybench-data](https://huggingface.co/datasets/BuptZZP/agentmemorybench-data)

先登录 Hugging Face（若页面要求同意数据条款，同意后会自动通过，无需人工审批）：

```bash
pip install -U huggingface_hub
hf auth login
```

#### 下载方式

- **方式 A：按需极速下载指定基准（推荐）**：
  无需下载整套 ~5.6 GB 完整仓库，按需仅拉取当前实验所需数据：
  ```bash
  # 仅下载 LoCoMo（约 2.7 MB，秒级完成，推荐首选用于冒烟探活）
  hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "locomo/**" --local-dir data

  # 仅下载 MemBench（约 625 MB，涵盖 0-10k 与 100k 轨迹）
  hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "membench/**" --local-dir data

  # 仅下载 HaluMem（约 134 MB）
  hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "halumem/**" --local-dir data

  # 下载 LongMemEval（约 2.8 GB）或 BEAM（约 1.2 GB）
  hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "longmemeval/**" --local-dir data
  hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "BEAM/**" --local-dir data
  ```

- **方式 B：下载全量数据集（约 5.6 GB）**：
  ```bash
  hf download BuptZZP/agentmemorybench-data --repo-type dataset --local-dir data
  ```

请在项目根目录运行，或用 `--project-root` 指向项目根。适配器读取的相对路径是：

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

当前仓库已完整收录五大基准（`locomo`、`longmemeval`、`membench`、`halumem`、`BEAM`）。下载后可在 `data/` 下使用 `shasum -a 256 -c checksums.sha256` 校验文件完整性。切勿将 `data/` 提交进 Git。各上游数据集仍保留其原始许可证。

---

### 4. 运行评测实验

#### ⚡ 30 秒极速上手体验（配合内置参考记忆服务）

无需配置复杂的外部服务或 Docker 容器即可体验 MemBridge 的标准 C/S 评测：

```bash
# 终端 1: 启动参考记忆服务 (纯 Python 标准库，0 外部依赖)
python examples/memory_server.py --port 8000

# 终端 2: 运行打包好的五基准 12 题固定冒烟套件（需在 .env 配置 API_KEY）
uv run membridge run -b all --smoke --server-url http://127.0.0.1:8000
```

#### 方式 A：一键固定五基准冒烟测试（12 题全分支探活）

启动 Memory Server 后运行固定冒烟集合，一次覆盖 LoCoMo（2 题）、LongMemEval（5 题）、BEAM（2 题）、MemBench（1 题）与 HaluMem（2 题）：

```bash
uv run membridge run -b all --smoke --server-url http://127.0.0.1:8002 -w 2
```

> **`--smoke` 的作用**：直接加载打包在 [`src/memory_benchmark/fixtures/smoke/`](src/memory_benchmark/fixtures/smoke/data/locomo/locomo10.json) 下的极小原始格式 fixture（共 12 题、14 个 session、约 12 次 Answer + 11 次 Judge + 1 次 EM）。冒烟使用独立的 `smoke_*` 实验目录并标记 `formal_eligible=false`，绝不混入正式融合统计。

#### 方式 B：全量正式评测（单基准或全套件）

通过 `--server-url` 与 `--server-method`/`--server-version` 声明黑盒被测系统并执行正式评测：

```bash
# 1. 单基准正式评测（默认读取 configs/benchmarks/locomo.yaml 的 metrics 与 variant）
uv run membridge run \
  -b locomo \
  --server-url http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0

# 2. 顺序跑完 suite 中的全部五个 Benchmark 并自动输出融合报告
uv run membridge run \
  -b all \
  --server-url http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0 \
  -w 4
```

#### 方式 C：阶段解耦与离线复用（写入 / 检索 / 重答 / 评分 / 聚合分离）

当记忆建库成本高，或需要多次离线更换答题 Prompt/Model 与重评分时（注意：HaluMem 属流式基准，启动前禁止拆分为独立 `ingest`/`query`，但支持离线 `answer`/`eval`）：

```bash
# 阶段 1：仅写入静态对话历史（不调答题模型）
uv run membridge ingest -b locomo --run-id exp_locomo_01 --server-url http://127.0.0.1:8002

# 阶段 2：校验同源 ingest 已完成后检索并生成回答
uv run membridge query -b locomo --run-id exp_locomo_01 --server-url http://127.0.0.1:8002

# 可选离线重答：直接复用已落盘的 formatted_memory，零次访问 Memory Server
uv run membridge answer --run-dir outputs/exp_locomo_01

# 阶段 3：离线打分并生成原生独立报告（自动记录本次实际 Judge 配置）
uv run membridge eval --run-dir outputs/exp_locomo_01 --metrics f1,llm_judge

# 融合聚合：显式选取 5 份完整、兼容的单基准实验产物，计算 6 类微平均总分
uv run membridge aggregate \
  --runs outputs/run_locomo outputs/run_longmemeval outputs/run_beam outputs/run_membench outputs/run_halumem \
  --output outputs/fusion_report.json
```

---

## 命令行参数完整参考 (CLI Reference)

MemBridge 采用 **子命令（Subcommand）流水线架构**：

| 子命令 (Subcommand) | 核心职责 | 是否访问 Memory Server |
| :--- | :--- | :--- |
| `run` *(缺省默认)* | 单基准或 `-b all` 五基准全流程（写入 $\rightarrow$ 检索答题 $\rightarrow$ 评分 $\rightarrow$ 原生/融合报告） | 是 |
| `ingest` | 阶段一：仅向 Memory Server 写入静态对话历史（流式 `halumem` 禁用） | 是 |
| `query` | 阶段二：校验 `ingest` 完成后检索并生成回答（流式 `halumem` 禁用） | 是 |
| `answer` | 离线重答：基于已保存的 `formatted_memory` 重新调用 Answer LLM | 否 |
| `eval` | 阶段三：离线打分并输出 `native_report.<metric>.json`，写入当前实际 Judge 配置 | 否 |
| `aggregate` | 显式校对 5 基准完整度与协议兼容性，输出 6 类微平均融合报告 | 否 |

### 1. 通用、数据与连接选项

| 参数 (Option) | 短选项 | 默认值 | 取值范围 / 示例 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| `--benchmark` | `-b` | `locomo` | `locomo`, `longmemeval`, `halumem`, `beam`, `membench`, `all` (`run`) | 目标评测基准或 `all`（五基准融合套件）。 |
| `--variant` | `-V` | profile 默认值 | 如 `s_cleaned`, `100k`, `0_10k`, `medium` | 单基准数据子集变体（`configs/benchmarks/*.yaml` 指定）。 |
| `--smoke` | - | `False` | 标志位 | 运行随代码打包的 5 基准 12 题固定原始冒烟数据，结果标记 `formal_eligible=false`。 |
| `--server-url` | `-u` | `http://127.0.0.1:8002` | `http://127.0.0.1:8002` | 被测 Memory Server 的 HTTP 根地址。 |
| `--server-method` | - | `undeclared` | 字符串（如 `mem0`） | 调用方声明的黑盒记忆系统名称，存入 `manifest.json` 供融合校验。 |
| `--server-version` | - | `undeclared` | 字符串（如 `v1.2`） | 调用方声明的黑盒记忆系统版本/配置标识。 |
| `--max-workers` | `-w` | `1` | 整数（如 `4`, `10`） | 会话级多线程并发 Worker 数；完成一个 Conversation 立刻持久化并在结尾按原始顺序整理。 |
| `--run-id` | - | 自动生成唯一 ID | 字符串（如 `exp_locomo_01`） | 实验 ID（产物位于 `outputs/{run_id}/`）。已有非空目录会拒绝写入。 |
| `--timeout-seconds` | - | `1800` | 正数 | `/ingest` 与 `/retrieve` HTTP 读超时秒数。 |
| `--print-config` | - | `False` | 标志位 | 打印密钥脱敏后的有效配置 JSON 快照并退出。 |
| `--project-root` | - | `.` | 路径字符串 | 项目根目录路径。 |

### 2. 指标、离线复用与聚合选项

| 参数 (Option) | 短选项 | 适用子命令 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| `--metrics` | - | `run`, `eval` | 各基准 profile 默认指标 | 逗号分隔指标（`f1`, `exact_match`, `llm_judge`）。 |
| `--mock-llm` | - | `run`, `query`, `answer` | `False` | 强制使用本地 `FakeAnswerLLMClient`（标记 `is_mock=true`，不可入正式聚合）。 |
| `--run-dir` | - | `answer`, `eval` | **必填** | 目标实验目录路径。 |
| `--runs` | - | `aggregate` | **必填** | 显式传入的 5 个完整单基准运行目录列表。 |
| `--diagnostic` | - | `aggregate` | `False` | 允许为不完整/`mock`/`smoke`/不兼容运行生成标注 `provisional=true` 的诊断报告。 |
| `--output` | - | `aggregate` | `None` | 指定融合报告输出 JSON 文件路径。 |

---

## 常用评测场景示例 (Cookbook)

#### 场景 1：五基准 12 题固定冒烟探活（真实 HTTP + 2 并发）
```bash
uv run membridge run -b all --smoke --server-url http://127.0.0.1:8002 -w 2
```

#### 场景 2：打印有效脱敏配置快照核对模型与 Prompt 来源
```bash
uv run membridge run -b beam --print-config
```

#### 场景 3：单基准全量高并发正式评测
```bash
uv run membridge run \
  -b locomo \
  --server-url http://127.0.0.1:8002 \
  --server-method my-memory --server-version v1.0 \
  -w 10
```

#### 场景 4：离线重答并重评分（不调用外部记忆服务）
```bash
uv run membridge answer --run-dir outputs/locomo_http
uv run membridge eval --run-dir outputs/locomo_http --metrics f1,llm_judge
```

#### 场景 5：显式聚合五套完整结果生成 6 类微平均报告
```bash
uv run membridge aggregate \
  --runs outputs/r_locomo outputs/r_longmemeval outputs/r_beam outputs/r_membench outputs/r_halumem \
  --output outputs/suite_fusion.json
```
