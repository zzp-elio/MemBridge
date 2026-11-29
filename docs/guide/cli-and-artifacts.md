# CLI 参数、HTTP 协议与实验产物参考

本页集中维护 MemBridge 的完整 HTTP 接口字段说明、终端输出与日志规范、`outputs/<run_id>/` 产物结构，以及 CLI 子命令和参数总表。

## 1. HTTP 标准协议明细

被测记忆服务（Memory Server / Docker 容器）只需暴露 `POST /ingest` 与 `POST /retrieve` 两个接口，并统一返回 `Result[T]` JSON 包装体。MemBridge 默认显式字段白名单序列化：只发送记忆写入与检索必需字段，不透传标准答案、题目类别、选项列表或内部标识。

### `POST /ingest`

按单个 **Session** 写入对话历史。

- **请求字段 (`IngestRequest`)**:
  - `isolation_key` (`str`, 必填)：隔离分区键（格式 `{run_id}_{conversation_id}`），用于隔离不同运行及不同对话；
  - `session` (`Session`, 必填)：
    - `session_id` (`str`)：Session 唯一标识，建议服务端以 `(isolation_key, session_id)` 作为幂等键；
    - `session_time` (`str | null`)：Session 级时间锚点（如 `"2023-05-10 14:30:00"` 或 `null`）；
    - `turns` (`list[Turn]`)：按原序排列的轮次数组：
      - `turn_id` (`str`)：轮次 ID；
      - `speaker` (`str`)：发言方标识（`user`/`assistant` 或 LoCoMo 具名角色如 `"Caroline"`、`"Bob"`）；
      - `turn_time` (`str | null`)：轮次级时间（无则 `null`）；
      - `content` (`str`)：对话文本正文。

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

- **响应 (`Result[None]`)**:

```json
{
  "code": 200,
  "message": "ok",
  "data": null,
  "latency_ms": 15.2
}
```

> **时间回退与立即可见性**：时间解析应优先读取 `turn.turn_time`，为空时回退至 `session.session_time`。`/ingest` 返回 `code == 200` 即视为后续 `/retrieve` 必须可检索该 Session 内容。

### `POST /retrieve`

根据测试问题检索记忆，返回纯文本 `formatted_memory`（不得在被测服务侧直接作答）。

- **请求字段 (`RetrieveRequest`)**:
  - `isolation_key` (`str`, 必填)：必须与写入分区键一致；
  - `query` (`str`, 必填)：问题正文；
  - `question_time` (`str | null`)：题目提问时点（供相对时间推理，无则 `null`）。

```json
{
  "isolation_key": "locomo_run1_conv01",
  "query": "Where did Alice move recently?",
  "question_time": "2023-05-15"
}
```

- **响应 (`Result[RetrievePayload]`)**:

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

- **双轨延迟语义**：`latency_ms` 为服务端可选自报计算耗时（缺省保持 `null`，上报错为 `0` 则保留 `0`）；MemBridge 在客户端使用 `time.perf_counter()` 独立记录完整 HTTP 往返耗时（Wall-Clock Latency），两者互不覆盖。
- **可选鉴权头**：若环境变量设置了 `MEMORY_SERVER_TOKEN`，客户端在请求头附带 `Authorization: Bearer <token>`（运行日志会对常见凭据格式和已配置的环境变量密钥进行脱敏）。

---

## 2. 终端实时进度与结构化日志

MemBridge 严格分离 **结构化结果通道 (`stdout`)** 与 **进度/诊断通道 (`stderr`)**：

- `stdout` 仅输出最终 JSON 结果（例如单基准运行摘要、阶段统计或 `--print-config` 配置快照），便于管道重定向或脚本解析；
- `stderr` 输出启动参数摘要与实时进度：
  - 交互式 TTY 终端启用基于 Rich `Progress` 的实时进度条（展示阶段名称、进度条、完成数/总数、百分比、已用耗时与活跃 worker/汇总信息）；
  - 非 TTY（重定向文件、管道、CI、`NO_COLOR`、`TERM=dumb`）自动降级为按步长/时间间隔节流的 `[progress] ...` 纯文本行，不含 ANSI 转义序列或 `\r`；
  - 静态执行呈现两阶段（`Ingest` -> `Retrieve & Answer`）；HaluMem 流式执行同步追踪双进度条（`Ingest (streaming)` 与 `Retrieve & Answer (interleaved)`）；
  - HTTP `/retrieve` 重试、LLM Judge 重试、局部异常与最终摘要均经由脱敏边界后记录。常见凭据格式、已配置的环境变量密钥和敏感结构化字段会被遮蔽；第三方服务的任意自由文本不保证完全脱敏。分享日志和含原始上下文的实验产物前，请自行检查。

---

## 3. 实验产物目录 (`outputs/<run_id>/`)

每次独立运行会在 `outputs/<run_id>/` 下隔离落盘产物；`run` 与新开 `ingest` 拒绝覆盖非空目录。使用 `run -b all` 执行全套件时，除各自目录 `outputs/<suite_run_id>__<benchmark>/` 外，还会生成融合汇总文件 `outputs/<suite_run_id>_aggregate.json`。

```text
outputs/<run_id>/
├── manifest.json                         # 数据集与题目 SHA-256、阶段快照、脱敏协议配置与服务声明
├── checkpoints/
│   └── conversation_status.json          # 对话粒度的完成/失败状态与错误信息
├── artifacts/
│   ├── public_questions.jsonl            # 方法可见题目、原始类别与六大能力映射标签
│   ├── evaluator_private_labels.jsonl    # 私有参考答案、BEAM rubric 与 HaluMem key points
│   ├── answer_prompts.prediction.jsonl   # 保存的 formatted_memory、完整 Answer Prompt 与检索统计
│   ├── method_predictions.jsonl          # 模型作答文本及 Answer LLM token usage
│   └── answer_scores.<metric>.jsonl      # 逐题得分、判分状态、rubric_results 与 event_ordering_metrics
├── summaries/
│   ├── summary.json                      # 黑盒 ingest/retrieve 耗时分布与返回记忆上下文长度统计
│   ├── summary.<metric>.json             # 单指标主汇总、原生题型分组得分与预测文件 SHA-256 校验值
│   └── native_report.<metric>.json       # 原生基准独立报告（不混入六大能力映射）
└── logs/
    ├── run.log                           # 脱敏运行日志（含 DEBUG 级单次交互细节与 INFO/WARNING/ERROR 终端摘要）
    └── events.jsonl                      # 脱敏结构化事件流（stage/conversation/retry/eval/warning/error）
```

> 若从仓库目录之外调用已安装环境，请传入 `--project-root <MemBridge仓库路径>`，框架据此定位默认配置与资源（如 `configs/application.yaml` 与 `configs/suite.yaml`）。

---

## 4. CLI 子命令与参数总表

### 子命令

| 子命令 | 核心职责 | 访问 Memory Server |
|---|---|---|
| `run` *(默认)* | 执行单基准或 `-b all` 五基准融合套件全流程 (`Ingest` -> `Retrieve & Answer` -> `Eval`) | 是 |
| `ingest` | 阶段一：仅写入静态对话历史（支持显式 `--resume`；流式 `halumem` 拒绝执行） | 是 |
| `query` | 阶段二：校验证已完成的静态 `ingest` 目录后，检索记忆并生成回答（流式 `halumem` 拒绝执行） | 是 |
| `answer` | 离线重答：直接复用 `answer_prompts.prediction.jsonl` 中的 `formatted_memory` 重跑 Answer LLM | 否 |
| `eval` | 阶段三：离线计算逐题得分、`summary.<metric>.json` 与 `native_report.<metric>.json` | 否 |
| `aggregate` | 校验显式 `--runs` 列表中的实验协议一致性与覆盖完整性，输出 6 类能力融合报告 | 否 |

### 通用数据、连接与执行参数

| 参数 | 短选项 | 默认值 | 可选值 / 示例 | 说明 |
|---|---|---|---|---|
| `--benchmark` | `-b` | `locomo` | `locomo`, `longmemeval`, `halumem`, `beam`, `membench`, `all` (`run`) | 目标基准名称；`run` 子命令支持 `all` 运行全套件 |
| `--variant` | `-V` | 配置默认变体 | `locomo10`, `s_cleaned`, `100k`, `0_10k`, `medium` | 单基准数据变体（不可与 `-b all` 联用） |
| `--smoke` | - | `False` | 标志开关 | 运行随包分发的 12 题固定格式冒烟数据（`formal_eligible=false`） |
| `--server-url` | `-u` | `http://127.0.0.1:8002` | `http://127.0.0.1:8002` | 被测 Memory Server HTTP 地址（`query`/`ingest --resume` 若与此前不一致会在 `stderr` 告警） |
| `--server-method` | - | `None`（`run`/`ingest` 记为 `undeclared`，后续阶段可继承） | 如 `mem0` | 显式声明被测系统名称（写入 `manifest.json`；正式 `aggregate` 拒绝 `undeclared`） |
| `--server-version` | - | `None`（`run`/`ingest` 记为 `undeclared`，后续阶段可继承） | 如 `v2.0.4` | 显式声明被测系统版本或配置标识（写入 `manifest.json`；正式 `aggregate` 拒绝 `undeclared`） |
| `--max-workers` | `-w` | `1` | 正整数（如 `2`, `4`） | 对话级或评测级并发 worker 数；相同 `isolation_key` 内部始终严格保序串行 |
| `--run-id` | - | 自动生成唯一 ID | 如 `exp_locomo_01` | 实验运行 ID（写入 `outputs/<run_id>/`；已有目录报错，仅 `query`/`ingest --resume` 复用） |
| `--resume` | - | `False` | 标志开关（仅 `ingest`） | 仅允许针对未完成的静态独立 `ingest` 从头重发全量 Session（依赖服务端幂等去重；拒绝流式基准） |
| `--timeout-seconds` | - | `1800` | 正浮点数 | `/ingest` 与 `/retrieve` 单次 HTTP 读取超时（秒） |
| `--print-config` | - | `False` | 标志开关 | 打印密钥脱敏后的有效配置快照 JSON 并退出，不发起外部请求 |
| `--project-root` | - | `.` | 目录路径 | 显式指定 MemBridge 项目根目录（用于解析 `configs/`、`data/` 与 `outputs/`） |

### 指标、离线复用、汇总与调试参数

| 参数 | 适用子命令 | 默认值 | 说明 |
|---|---|---|---|
| `--metrics` | `run`, `eval` | 基准配置默认指标 | 逗号分隔指标列表（支持 `f1`, `exact_match`, `llm_judge`） |
| `--mock-llm` | `run`, `query`, `answer` | `False` | 使用确定性本地假 Answer LLM（`is_mock=true`；注意非 `f1`/`exact_match` 指标的评测阶段仍受 `--metrics` 控制） |
| `--run-dir` | `answer`, `eval` | 必填 | 已有实验运行目录路径（如 `outputs/exp_01`） |
| `--runs` | `aggregate` | 必填 | 待校验并融合的一个或多个实验目录路径列表 |
| `--diagnostic` | `aggregate` | `False` | 允许对非正式结果（smoke/mock/残缺/阶段异常）输出标明 `provisional=true` 的诊断融合报告 |
| `--output` | `aggregate` | `None` | 可选，融合报告 JSON 输出路径 |
| `-c`, `-q`, `--max-sessions`, `--max-turns` *(隐藏调试参数)* | `run`, `ingest`, `query` | `None` | 按对话/题数/Session 数/轮次截断本地子集用于排查调试；产物标记 `dataset_was_truncated=true` 且不可进入正式融合 |

## 5. 常用命令示例 / Workflow examples

以下命令均从仓库根目录运行，已配置模型及 Memory Server；真实评测会产生模型 API 调用。请使用与所选基准对应的数据文件。

### 静态分阶段评测 / Staged static evaluation

```bash
uv run membridge ingest -b beam -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1 -w 4 --run-id mymem_beam_01

# Optional: replay ONLY an incomplete static ingest, with the original data,
# run ID and persistent server state; the server must support safe idempotent replay.
uv run membridge ingest --resume -b beam -u http://127.0.0.1:8002 \
  -w 4 --run-id mymem_beam_01

# After ingest has completed successfully:
uv run membridge query -b beam -u http://127.0.0.1:8002 \
  -w 4 --run-id mymem_beam_01
uv run membridge eval --run-dir outputs/mymem_beam_01 -w 4
```

恢复不是跨存储事务；不确定失败批次可安全重放时使用新的 Run ID，或由接入方先恢复干净状态。HaluMem 不支持拆分 ingest/query 和 resume。See [experiment reuse](experiments-and-reporting.md) and [Mem0 persistence notes](../../integrations/mem0/README.md).

### 离线重答、重评与融合 / Offline answer, eval and aggregation

```bash
# Re-answer from saved memory, then score the new predictions.
uv run membridge answer --run-dir outputs/mymem_beam_01 -w 4
uv run membridge eval --run-dir outputs/mymem_beam_01 --metrics llm_judge -w 4

# Formal fusion: replace these paths with five existing, complete,
# compatible runs of the fixed suite.
uv run membridge aggregate \
  --runs outputs/mymem_locomo outputs/mymem_longmemeval outputs/mymem_beam \
         outputs/mymem_membench outputs/mymem_halumem \
  --output outputs/mymem_formal_fusion.json
```

离线表示不访问 Memory Server，重答或 Judge 仍可能调用模型 API。使用 `--diagnostic` 可查看非正式实验的汇总。

### 小规模零 API 调试 / Small API-free check

先启动本地参考服务，并下载 LoCoMo 数据。Start the local reference server and download LoCoMo first.

```bash
uv run membridge run -b locomo -c 1 -q 2 \
  -u http://127.0.0.1:8000 --mock-llm --metrics f1 \
  --run-id debug_subset_01
```

仅适用于本地 echo 服务；真实 Memory Server 自身仍可能调用外部接口。This run is diagnostic and excluded from formal fusion.
