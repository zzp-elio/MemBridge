# MemBridge · 目标架构设计

> 日期：2026-11-28 | 本轮重构目标架构（非当前实现说明）
>
> 基线：MemBridge main `74331c47e95072566596a3ea458ce69479e7dc94`。实际本地工作树及任务进度以源码和 STATE.md 为准。
>
> 阅读顺序：[AGENTS.md](../AGENTS.md) → [本文](architecture.md) → [决定 001](decisions/001-refactor-contract.md) → [STATE.md](../STATE.md) 与当前任务卡。本文从全局解释系统如何协作；决定 001 定义业务约束，任务卡定义实施范围，STATE 记录进度。本文中的模块名、命令及产物布局是建议，不要求机械搬迁目录。若与已采纳决定冲突，以决定为准，并记录需要澄清的差异。

## 1. 系统定位与边界

MemBridge 是一个面向 Agent 长期记忆系统的本地 CLI 评测工具。其价值在于让不同记忆系统在同一个 Benchmark 的固定数据、Answer LLM、Answer Prompt、评分规则与 Judge 配置下接受评测，尽量控制下游实验变量。不同 Benchmark 可以使用各自的官方评测协议。

被测 Memory Server 为独立黑盒 HTTP 服务。MemBridge 主动写入历史、提出检索请求、生成答案、计算分数与报告；服务端负责组织、更新和检索记忆，不负责答题。服务端可以采用任意 embedding、存储、摘要、图谱或检索机制。准确率与效率分别报告，不宣称已经控制黑盒内部所有变量。

本轮保留 LoCoMo、LongMemEval、BEAM、MemBench、HaluMem；同时支持原生独立评测与六类能力融合评测。不是公共排行榜、Web 平台或另一个记忆系统。不引入 Coordinator、任务数据库、分布式队列、自动实验发现等架构。

## 2. 总体架构

```mermaid
flowchart TB
    U[用户 / CLI] --> R[Runner：评测编排]
    C[全局配置 / Benchmark profile / suite] --> R
    D[五种原始 Benchmark 数据] --> A[Benchmark Adapters]
    A --> E[统一领域实体]
    E --> R
    R --> H[HTTP Memory Provider]
    H -->|ingest / retrieve| M[独立 Memory Server]
    M -->|formatted_memory| H
    H --> R
    R --> B[Answer Reader]
    B --> L[Answer LLM]
    L --> B
    B --> R
    R --> S[实验产物存储]
    S --> V[Evaluation Runner]
    V --> J[Evaluator：EM / F1 / LLM Judge]
    J --> K[Judge LLM：需要时调用]
    K --> J
    J --> V
    V --> S
    S --> P[Reporting]
    P --> N[原生 Benchmark 报告]
    P --> F[融合 Benchmark 报告]
```

核心路径只有一条：加载与转换 → 按时间线写入及检索 → 统一答题 → 逐题评分 → 统计。独立评测、融合评测、冒烟测试使用同一套执行机制。区别仅在输入集合、执行范围、配置和报告口径；不建立平行的 Runner 体系。

## 3. 模块职责与依赖

尽量沿用现有 `src/memory_benchmark/`；重构的重点是职责归位，而不是增加层数。

| 模块（逻辑边界） | 输入 → 输出 | 职责与禁止事项 |
|---|---|---|
| CLI / `__main__.py` | 参数 → 调用相应入口 | 解析参数、装配依赖、展示结果；不内嵌评测循环 |
| Config | YAML、环境、CLI 参数 → 有效配置 | 校验、继承、脱敏快照；不发网络请求 |
| `benchmark_adapters/` | 原始数据 → Dataset | 转换原生结构、保留原生标签；不强制删掉不能映射六类的题 |
| `core/` | 领域实体及纯规则 | 数据模型、能力映射、必要校验；不依赖 Runner 或外部模型 |
| Provider / Protocol | 请求 → Result | HTTP 序列化、响应解析、有限重试；不透传内部题目与私有元数据 |
| `readers/` | Question + formatted_memory → AnswerResult | 按 profile 构建 Prompt、调用答题模型；不持有标准答案 |
| `evaluators/` | Question + AnswerResult + GoldAnswerInfo → MetricResult | 单题评分；不做实验调度或总分聚合 |
| `runners/` | Dataset、Provider、Reader、Evaluator、配置 → 执行产物 | 编排时序、有限并发、异常记录；不理解各原生数据文件结构 |
| Reporting | 逐题分数 + manifest → 报告 | 兼容性校验、筛选、统计；纯离线，不调用模型 |
| `storage/` | 记录 → 文件，文件 → 记录 | 路径、JSONL、原子写入与读取；不决定评分语义 |

依赖方向：CLI 装配上层流程；Runner 调用能力模块；Adapter、Provider、Reader、Evaluator 依赖统一领域契约；Reporting 读取产物；底层模块不反向调用 CLI/Runner。新增文件仅为解决真实职责冲突。无需为每个阶段创建 Manager、Service 或抽象工厂。

## 4. 数据模型与网络边界

```mermaid
classDiagram
    Dataset "1" --> "*" Conversation
    Conversation "1" --> "*" Session
    Session "1" --> "*" Turn
    Conversation "1" --> "*" Question
    Conversation "1" --> "*" GoldAnswerInfo
    Question .. GoldAnswerInfo : question_id关联
    class Turn {
        turn_id
        speaker
        content
        turn_time
    }
    class Session {
        session_id
        session_time
        turns
    }
    class Question {
        question_id
        text
        question_time
        category
        capability
        options
        after_session_id
    }
```

图中展示关键字段，不是完整内部 schema。Adapter 可保存来源信息和私有评测标签。Question 属于 Conversation，可指定在某个 Session 后提问；不是普通历史 Turn。标准答案仅供评分使用，不能被 HTTP Provider 或 Answer Reader 消费。

### 4.1 HTTP 契约

`POST /ingest` 请求：

```json
{
  "isolation_key": "exp01_locomo_conv01",
  "session": {
    "session_id": "s1",
    "session_time": "2023-05-08T13:56:00",
    "turns": [
      {"turn_id":"t1","speaker":"Caroline","content":"I live in Beijing.","turn_time":null},
      {"turn_id":"t2","speaker":"Melanie","content":"How do you like it?","turn_time":null}
    ]
  }
}
```

成功响应：`{"code":200,"message":"ok","data":null,"latency_ms":125.6}`。

`POST /retrieve` 请求：

```json
{
  "isolation_key": "exp01_locomo_conv01",
  "query": "Where does Caroline live?",
  "question_time": null
}
```

成功响应：

```json
{
  "code": 200,
  "message": "ok",
  "data": {"formatted_memory": "Caroline lives in Beijing."},
  "latency_ms": 36.2
}
```

以上为合成示例，不是原始 LoCoMo 数据。约束如下：

- 一次 ingest 传一个 Session 的有序消息列表；不逐 Turn 发请求。服务端如何消费批次由其自行决定。
- speaker 是发言者标识，LoCoMo 保留姓名，不强行映射为 user/assistant；有真实角色语义的 agent 可归一化为 assistant。时间缺失为 null；Turn 时间优先，否则参考 Session 时间。图片 caption 可文本化并保留信息。
- isolation_key 对整个 Conversation 唯一，跨实验、跨 Benchmark 不冲突。示例字符串仅示意，实际编码应避免拼接歧义。
- 幂等由 `(isolation_key, session_id)` 标识；相同批次重试不得重复写入。不能假设任意旧服务都遵守该契约。ingest 成功表示当期信息已可供检索；默认不传 is_last_session（真实兼容依赖按决定 001 核查）。
- 对外使用字段白名单，不直接序列化内部实体。删除 top_k、question_id、normalized_role、普通/私有 metadata 等非协议字段；选项只提供给 Answer Reader。
- formatted_memory 是自由文本；空串合法，缺失或非字符串不合法。服务端延迟可缺失，不用客户端耗时填补。不强制记忆长度；模型物理上下文超限须明确处理，禁止静默裁剪并冒充同一协议结果。

## 5. 执行流水线与并发

### 5.1 静态评测

```mermaid
sequenceDiagram
    participant R as Runner
    participant M as Memory Server
    participant A as Answer LLM
    participant S as Storage
    participant J as Evaluator
    loop 当前 Conversation 的所有 Session，按序
        R->>M: ingest(session)
        M-->>R: 成功确认
    end
    loop 当前 Conversation 的所有问题，按序
        R->>M: retrieve(query, question_time)
        M-->>R: formatted_memory
        R->>A: profile Prompt + memory + question
        A-->>R: answer
    end
    R->>S: 保存已完成的 Conversation 及逐题记录
    R->>J: 离线评分（答案与 gold）
    J->>S: 保存逐题分数
```

静态数据允许将全量写入、检索答题、离线评分拆开。上图的评分位置是逻辑边界，不要求每个 Conversation 单独启动一个 Evaluator；可在预测阶段整体结束后批量评分。

### 5.2 流式评测（HaluMem QA）

```mermaid
sequenceDiagram
    participant R as Runner
    participant M as Memory Server
    participant A as Answer LLM
    R->>M: ingest(S1)
    M-->>R: ok
    R->>M: retrieve(Q1, after S1)
    M-->>R: memory at S1
    R->>A: Answer Q1
    A-->>R: A1
    R->>M: ingest(S2)
    M-->>R: ok
    R->>M: retrieve(Q2, after S2)
    M-->>R: memory at S2
    R->>A: Answer Q2
    A-->>R: A2
```

按 `after_session_id` 放置问题；缺失绑定的尾题在全部 Session 后执行，无效绑定报错。不能先写入 S2 再回头检索 Q1。流式数据可以离线重答、重评，但不允许完整 ingest 后补查历史时点；不引入时间快照服务。除原始数据明确包含相应消息外，评测 Q/A 不自动写回记忆。

### 5.3 并发单位

```mermaid
flowchart LR
    Q[Conversation 任务列表] --> T[ThreadPoolExecutor: max_workers]
    T --> W1[A: S1 → S2 → QA]
    T --> W2[B: S1 → QA1 → S2 → QA2]
    T --> W3[C: S1 → S2 → QA]
    W1 --> P[完成结果收集 / 单一写入边界]
    W2 --> P
    W3 --> P
    P --> O[实验产物]
```

每个 Worker 执行一个完整 Conversation，完成后接下一个；图中静态/流式任务并列用于解释调度单元，不要求单次运行混合不同 Benchmark。不同空间可并发，同一空间内所有请求保序。默认 worker=1，按需增加。`run -b all` 首版可以顺序运行五个 Benchmark，不额外嵌套线程池。

单个任务失败应记录状态和原因，其他任务继续；保留已完成结果。并发不代表服务端天然线程安全，隔离与幂等是接入方职责；MemBridge 负责按契约发送请求。延迟和吞吐量受 worker 数量、网络与服务负载影响，不混为能力分数。

## 6. 双模式评测与结果复用

```mermaid
flowchart TB
    D[原生问题与能力标签] --> X[选择本次评测范围]
    X --> P[同一执行及逐题评分流水线]
    P --> S[逐题分数及配置快照]
    S --> N[独立报告：原生 category / 官方指标（不含 6 类汇总）]
    S --> C[验证 suite 覆盖及实验兼容性]
    C --> F[筛选六类能力，逐题等权]
    F --> G[融合报告：总分 / 六类分数 / 覆盖率]
```

独立模式按照经核实的原生协议选题和评分，仅输出原生题型与官方指标（不输出 6 类能力汇总；六类标签仅随逐题记录保存）。不能仅因 capability=null 就删掉原生题。融合模式使用固定 suite：五个 Benchmark 的版本/variant、样本集合（含固定题池与题目指纹）、能力映射和主评分规则。事实回忆、多证据综合、时间与顺序、记忆更新、拒答、个性化，每题一个主要标签。无法归类的题不进入融合统计。

完整独立结果可以复用于融合报告；只运行融合子集未必可生成完整原生报告。融合主分和每类能力分均为逐题等权平均（micro average），不是五个数据集均分。不同原生评分（如 BEAM 的 0/0.5/1 与选择题 0/1）须有固定、明确的归一化规则。优先采用上游协议，LoCoMo 自定义 Judge 单独标明；不能把目前配置直接宣称为官方复现。HaluMem 当前仅讨论 QA 范围。

完整性要求：保留预期题数、完成数、评分覆盖率、缺失预测、拒判和评分异常。可生成诊断统计，但未完成或未裁决的结果不得冒充完整、正式可比较成绩。不要用删题掩盖失败。冒烟、mock、任意临时子集不可作为正式聚合来源。

### 6.1 兼容性如何判定

- 全局共享协议：Answer/Judge 模型及语义配置、各 Benchmark profile、suite、协议与评分版本。五套 Prompt 不需要字符串相同，但必须属于同一套固定评测协议。
- 单 Benchmark 实际记录：数据版本和题目身份、评测范围、有效模型及 Prompt 配置、真实评分配置。不能仅凭 run_id、model name 或 hash 相同就忽略数据覆盖。
- Memory Server：方法、版本、内部配置标识由接入者声明，不宣称框架可以验证黑盒内部。运行路径、时间、密钥、worker 等非语义字段不作为主评分指纹；性能比较相关配置另记。
- 聚合时显式选择 run，验证逐题结果的唯一性、完整性和实际协议；遇到变化指出不兼容原因。不能确定旧结果来源时，不作为正式融合输入。无需数据库或自动搜索全部历史。

## 7. 实验产物与配置设计

已有 `storage/experiment_paths.py` 和逐题 JSONL 是基础。以下是建议逻辑结构，实际命名可以沿用现有路径：

```text
outputs/<run_id>/
  manifest.json                     # 数据身份、运行模式、配置快照/指纹、完成状态
  artifacts/
    public_questions.jsonl          # 公开题目、category、capability、时点
    evaluator_private_labels.jsonl  # 私有 gold
    answer_prompts.prediction.jsonl # formatted_memory、实际 prompt、检索耗时/长度
    method_predictions.jsonl        # 逐题答案及实际 Answer usage
    answer_scores.<metric>.jsonl    # 逐题分数、verdict、异常标记、评分配置关联
  logs/                             # 过程及失败信息（脱敏）
  summaries/                        # 原生报告及效率统计
```

同一个 run 内不同阶段的实际配置应可追溯，不允许离线重评分覆盖或错误沿用旧 Judge 配置。逐题关联至少使用 benchmark、variant、question_id（必要时 conversation_id），与固定数据身份核对。完成一个 Conversation 后尽早保存，通过单一写入方或原子分片避免并发写坏文件；最终报告按稳定顺序输出。中断后保留已保存结果，可离线重答/重评，不承诺自动恢复远程记忆状态或断点续跑。

```text
configs/
  application.yaml        # 通用模型、连接与运行配置
  benchmarks/
    locomo.yaml
    longmemeval.yaml
    beam.yaml
    membench.yaml
    halumem.yaml          # 各自 Prompt、参数、原生评分协议
  suite.yaml              # 融合范围、映射、主评分口径
.env                      # 私有 API key，禁止提交
```

优先级：全局默认 → Benchmark 专属 → CLI 显式覆盖。记录解析后的非密钥配置；API Key 不写入日志/产物/版本库。上述拆分是简化建议，不引入额外配置框架。每套 Prompt 的上游来源、版本和改动记录在调研文档，无法核实的标为未核实。

## 8. CLI 与复用关系

下表是目标能力，不是现有 CLI 的已验证语法。参数与最终实现保持一致。

| 命令（示意） | 访问 Memory Server | Answer LLM | Judge（如需要） | 作用 |
|---|---|---|---|---|
| `run -b locomo` | 是 | 是 | 是 | 单 Benchmark 完整流程 |
| `run -b all` | 是 | 是 | 是 | 执行 suite，生成融合报告 |
| `ingest -b locomo --run-id X` | 是 | 否 | 否 | 静态数据写入 |
| `query -b locomo --run-id X` | 是 | 是 | 否 | 核验并复用已写入空间 |
| 离线 `answer` | 否 | 是 | 否 | 用已保存的 formatted_memory 重答 |
| `eval --run-dir outputs/X` | 否 | 否 | 视指标 | 复用已生成答案重评 |
| `aggregate --runs X Y ...` | 否 | 否 | 否 | 读取并验证已有逐题分数 |

流式 Benchmark 禁止以独立 ingest/query 组合生成正式结果；其离线 answer/eval 仍然有效。静态 query 之前检查 ingest 已完成、数据与空间一致，不将本地 manifest 当成远程状态存在的绝对证明。复用上游产物时保留其来源与配置，失败不静默降级为另一条执行路径。

## 9. 测试架构

```mermaid
flowchart TB
    A[固定极小的五套原始格式 fixture] --> D[正式 Adapter / Runner]
    D --> M{外部依赖}
    M -->|pytest| F[本地 HTTP + 假 Answer/Judge]
    M -->|用户显式 smoke| R[真实 Memory Server + 真实模型]
    F --> P[同一产物及报告代码]
    R --> P
```

- 零外部 API 自动化测试：协议 JSON 白名单、空记忆、超时与重试、评分输出解析、配置兼容、时序、原生/融合分数、失败与保存等。使用本地 HTTP 与确定性 fake；不依赖真实 API 正确率。
- 极小固定冒烟集：LoCoMo 2、LongMemEval 5、BEAM 2、MemBench 1、HaluMem 2，共 12 题（实际以分支和 fixture 为准）。在当前默认配置下共 14 次 ingest、12 次 retrieve、12 次 Answer、13 次逐题/逐 rubric Judge（含 BEAM 两条题共 4 条 rubric 项，MemBench 为 EM，另按非空答句行数对 BEAM `event_ordering` 执行基于 LLM 的等价对齐判断，不含 Memory Server 自身调用及重试）。每 Session 少量短消息，LoCoMo 至少两隔离空间、一空间至少两个 Session。覆盖具名 speaker、时间、更新、拒答、偏好、rubric、`event_ordering`、选择题与流式插问。
- 并发正确性：3 个小 Conversation、各 2 Session、1 问题；worker=2/3；使用 barrier/event 与计数器验证重叠、上限、保序、隔离、单任务失败及结果完整。不要靠总耗时猜测并发；不做压力测试。
- 真实冒烟使用 `run -b <name|all> --smoke -w N` 的目标入口，独立 run_id 与报告标识。答案错误、合法空记忆、合法 UNDECIDABLE 均不算流程失败（拒判需提示）；协议、请求、解析、产物保存失败应明确失败。冒烟通过不保证真实准确率、长上下文及高负载。真实付费调用必须由用户显式授权。

## 10. 实施与文档关系

| 任务 | 对应本文章节 | 收口目标 |
|---|---|---|
| [task-001](tasks/task-001.md) | 1–4 | 核对基线，简化通信协议，退役 Coordinator |
| [task-002](tasks/task-002.md) | 3–5、7–8 | 核对上游评测规则，统一数据与执行流程、配置 |
| [task-003](tasks/task-003.md) | 6–8 | 逐题持久化、配置校验、两类报告及复用 |
| [task-004](tasks/task-004.md) | 9 | 极小冒烟集、并发回归、README 与真实源码指南 |

按 STATE 的实际进度继续，每次只认领一张卡，不因新增本文重新执行完成的任务。完成后用 `docs/guide/` 描述真实实现（实际模块、函数、数据流、验证及限制），不要将本文的目标图直接称作已实现架构。

尚需查证：五个上游数据与 Prompt/评分细节、已有 Memory Server 对旧字段的依赖、实际 CLI 和产物命名。参考 [重构基线](research/refactor-baseline.md) 和 [决定 001](decisions/001-refactor-contract.md)。本文件仅整合已讨论方案，不新增产品需求或修改原有任务授权。
