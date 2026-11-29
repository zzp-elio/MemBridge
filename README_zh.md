<div align="center">
  <img src="assets/membridge-mark.svg" alt="MemBridge" width="72" />
  <h1>MemBridge</h1>
  <p><strong>一个接口，五套基准，让记忆系统的评测更容易比较。</strong></p>
  <p>面向 AI Agent 长期记忆系统的轻量级评测框架。</p>
  <p>
    <a href="https://github.com/zzp-elio/MemBridge/actions/workflows/tests.yml"><img alt="Tests" src="https://github.com/zzp-elio/MemBridge/actions/workflows/tests.yml/badge.svg" /></a>
    <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&amp;logoColor=white" />
    <a href="LICENSE"><img alt="Apache-2.0" src="https://img.shields.io/badge/License-Apache--2.0-blue" /></a>
  </p>
  <p><a href="#快速开始">快速开始</a> · <a href="#评测基准">评测基准</a> · <a href="#接入记忆系统">系统接入</a> · <a href="#技术文档">文档</a> · <a href="README.md">English</a></p>
</div>

## 为什么做 MemBridge？

每接入一种新的记忆方法，都重新搭建一套评测流程，既耗费时间，也难以控制实验变量。MemBridge 将被测记忆系统与数据集、答题模型和评测器分离，让不同记忆方法在**同一基准的相同评测协议**下接受测试。

记忆系统只需实现两个 HTTP 接口。数据加载、会话调度、记忆检索、答题、评分与报告由 MemBridge 统一组织。

![系统架构：基准数据、MemBridge、外部记忆服务、答题模型、评测器和报告](assets/architecture.svg)

| | 核心能力 |
| --- | --- |
| **统一接入** | 不干涉被测记忆系统的内部算法，通过 HTTP 即可接入。 |
| **原生与融合评测** | 五个基准适配器，保留原生评分，提供固定六类能力融合评测。 |
| **实验复用** | 在支持的基准中分离写入、检索、答题和评分，复用已保存的产物。 |
| **工程化 CLI** | 对话级并发、实时进度、结构化日志，以及显式静态 Ingest 重发恢复。 |

## 快速开始

**环境要求：** Python 3.11+、[uv](https://docs.astral.sh/uv/) 以及兼容 OpenAI Chat Completions 的模型接口。

**1. 安装与配置**

```bash
git clone https://github.com/zzp-elio/MemBridge.git
cd MemBridge
uv sync
cp .env.example .env
# 在 .env 中填写 API_KEY、BASE_URL 和 MODEL_NAME
```

**2. 启动参考记忆服务**

```bash
uv run python examples/memory_server.py --port 8000
```

**3. 运行内置冒烟测试**（另开终端，在项目根目录执行）。

```bash
uv run membridge run -b all --smoke \
  -u http://127.0.0.1:8000 \
  --server-method reference-echo --server-version demo-v1 \
  -w 2 --run-id smoke_demo_01
```

无需下载数据集。冒烟套件覆盖**五个基准、12 道题**，在无重试的全新运行中发送 14 次 Session 写入请求。参考服务只在内存中保存文本；Answer 和 Judge 仍会调用已配置的模型接口，可能产生费用。

![离线冒烟测试的实际终端截图](assets/terminal-progress-smoke.svg)

*上图来自本地 echo 服务与 Stub LLM 的实际离线运行，展示实时进度与流程完成情况，不代表真实模型准确率。真实 Mem0 冒烟记录见下文。*

产物保存在 `outputs/smoke_demo_01__<benchmark>/` 及 `outputs/smoke_demo_01_aggregate.json`。冒烟报告仅用于流程诊断，不作为正式评测分数。新实验应使用新的 Run ID。

> 无外部 API 的验证可执行 `uv run pytest -q`；检查脱敏后的生效配置可执行 `uv run membridge run -b beam --print-config`。从仓库根目录运行，或通过 `--project-root` 指定项目根目录。

## 评测基准

| 基准 | 默认变体 | 原生题数 | 融合题数 | 评分方式 |
| --- | --- | ---: | ---: | --- |
| [LoCoMo](https://github.com/snap-research/locomo) | `locomo10` | 1,540 | 1,444 | 语义 Judge、Token F1 |
| [LongMemEval](https://github.com/xiaowu0162/LongMemEval) | `s_cleaned` | 500 | 500 | 题型定制 Judge、拒答 |
| [BEAM](https://github.com/mohammadtavakoli78/BEAM) | `100k` | 400 | 280 | 逐 Rubric 评分、事件排序 |
| [MemBench](https://github.com/import-myself/Membench) | `0_10k` | 3,400 | 1,600 | 选择题 Exact Match |
| [HaluMem](https://github.com/MemTensor/HaluMem) | `medium` | 3,467 | 1,952 | 流式 QA Judge |
| **合计** | | **9,307** | **5,776** | |

独立报告保留所选范围内的原生题型；融合报告选取 5,776 道已映射题目，按题等权统计，覆盖**事实召回、多跳综合、时序与事件顺序、记忆更新、拒答与边界、个性化偏好**六类能力。分数、覆盖率与效率分别报告。

LoCoMo 使用社区语义 Judge 并排除 category 5；HaluMem 仅评测 QA；BEAM 逐 Rubric 评分取均值，事件排序指标单列。详细口径参见[评测协议与差异](docs/research/benchmark-protocols.md)及[报告指南](docs/guide/experiments-and-reporting.md)。

## 接入记忆系统

被测系统可以作为独立进程或 Docker 容器运行，实现以下两个接口：

| 接口 | 输入 | 输出 |
| --- | --- | --- |
| `POST /ingest` | `isolation_key`、包含有序发言的完整 Session | `Result[None]` |
| `POST /retrieve` | `isolation_key`、检索问题、可空提问时间 | 包含 `formatted_memory` 的 `Result` |

服务端需按隔离键存储记忆，并确保成功写入的内容可用于后续检索。标准答案与私有标注不会传给被测记忆服务。按 `(isolation_key, session_id)` 实现持久幂等是推荐做法；**只有使用静态 Ingest 重发恢复时，才是必要条件**。

参见[完整 JSON 协议](docs/guide/cli-and-artifacts.md)与[最小 Python 参考服务](examples/memory_server.py)。

### 使用 Docker 接入 Mem0

仓库提供真实参考实现：**Mem0 OSS 2.0.4 + Qdrant**，包含持久化存储与轻量 HTTP Wrapper。

```bash
cp integrations/mem0/.env.example integrations/mem0/.env
# 配置记忆提取模型与 Embedding 模型的 API 参数
(cd integrations/mem0 && docker compose up -d --build --wait)

uv run membridge run -b all --smoke \
  -u http://127.0.0.1:8002 \
  --server-method mem0 --server-version 2.0.4-oss -w 2
```

根目录 `.env` 仍按快速开始中的方式配置 Answer/Judge。此命令会调用真实 LLM 与 Embedding API。参考接入已使用 `gpt-4o-mini` 和 `text-embedding-3-small` 完成全部 12 道冒烟题，验证的是端到端流程，而非全量评测准确率。

[Mem0 部署、持久化与使用边界](integrations/mem0/README.md) · [真实冒烟记录](docs/research/mem0-integration.md)

## 运行实验

按需从[数据集仓库](https://huggingface.co/datasets/BuptZZP/agentmemorybench-data)下载数据（遵守上游许可条款）。

```bash
pip install -U huggingface_hub
hf download BuptZZP/agentmemorybench-data --repo-type dataset \
  --include "locomo/**" --local-dir data
```

去掉 `--include` 即可下载完整数据包（约 5.6 GB）。全量运行可能产生较高模型调用费用，建议先执行冒烟测试。

```bash
# 单基准
uv run membridge run -b locomo -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1 -w 4

# 五基准完整套件
uv run membridge run -b all -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1 -w 4
```

![对话级并发与静态、流式评测的执行时序](assets/execution-concurrency.svg)

| 命令 | 用途 |
| --- | --- |
| `run` | 一站式完整评测 |
| `ingest` / `ingest --resume` | 写入静态历史；在服务端支持的前提下显式重发未完成实验 |
| `query` | 在静态写入完成后检索并答题 |
| `answer` | 复用已保存的记忆重新答题，不访问记忆服务 |
| `eval` | 对已保存的答案重新评分，不访问记忆服务 |
| `aggregate` | 汇总显式指定、协议兼容的实验结果 |

HaluMem 按历史时序交错写入与检索，不支持拆分 ingest/query 或重发恢复。离线重答与评分仍可能调用模型接口。正式融合需要完整固定套件与兼容评测协议。参见[CLI 与分阶段用法](docs/guide/cli-and-artifacts.md)和[实验复用指南](docs/guide/experiments-and-reporting.md)。

## 查看实验结果

每次实验在独立目录中保存配置快照、逐题答案与得分、原生报告、效率指标和日志。终端动态进度及警告输出到 `stderr`，最终 JSON 输出到 `stdout`。

```text
outputs/<run_id>/
├── manifest.json
├── artifacts/     # 检索上下文、预测答案与得分
├── checkpoints/   # Conversation 完成状态
├── summaries/     # 原生报告与效率统计
└── logs/         # run.log 和 events.jsonl
```

框架统计客户端观测到的请求耗时和返回记忆的 Token 数量，不推算被测记忆服务的内部 Token 开销。详见[实验产物说明](docs/guide/cli-and-artifacts.md)。

## 技术文档

| 系统设计 | 使用参考 |
| --- | --- |
| [整体架构](docs/architecture.md) | [HTTP 协议、CLI 与实验产物](docs/guide/cli-and-artifacts.md) |
| [流水线与并发](docs/guide/pipeline-and-concurrency.md) | [实验复用与报告统计](docs/guide/experiments-and-reporting.md) |
| [评测协议说明](docs/research/benchmark-protocols.md) | [Mem0 接入指南](integrations/mem0/README.md) |
| [技术指南目录](docs/guide/README.md) | [测试与验证范围](docs/testing.md) |

```bash
uv sync --group dev
uv run pytest -q
```

默认测试使用本地 HTTP 和模拟模型，不调用外部模型 API。完整数据加载测试需要本地基准文件。目前尚未执行 9,307 题全量真实评测或跨系统性能比较。

## 开源许可与致谢

MemBridge 基于 [Apache-2.0](LICENSE) 开源。感谢 LoCoMo、LongMemEval、BEAM、MemBench、HaluMem 及 Mem0 的作者与贡献者，上文基准名称均链接至对应的上游项目。

外部数据集和上游实现仍遵循各自的许可条款；框架许可不代表数据集的再分发许可。具体范围及 MemBench 数据再分发授权的未核实项见[上游许可说明](docs/research/benchmark-protocols.md)。
