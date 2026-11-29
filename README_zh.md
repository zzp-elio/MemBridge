# MemBridge

**面向 AI Agent 长期记忆系统的受控 C/S 评测框架。**

[![Tests](https://github.com/zzp-elio/MemBridge/actions/workflows/tests.yml/badge.svg)](https://github.com/zzp-elio/MemBridge/actions/workflows/tests.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

[English](README.md) | 简体中文

MemBridge 在同一实验基线下控制评测变量：使用相同基准数据、Answer Prompt、作答模型、裁判规则与统计口径来衡量不同长期记忆实现。被测记忆系统只需作为黑盒 HTTP 服务暴露 `POST /ingest` 与 `POST /retrieve` 两个接口；其余数据加载、时序调度、作答、离线打分与报告均由 MemBridge 统一完成。

- **五套基准，一套协议**：LoCoMo、LongMemEval、BEAM、MemBench 与 HaluMem（原生共 **9,307** 题，6 类能力融合映射 **5,776** 题）。
- **严格隔离与防泄露**：请求字段显式白名单传输；标准答案、私有标注与评分规则始终保留在 MemBridge 本地离线端。
- **阶段解耦与低成本复现**：支持独立 `ingest`、显式 `ingest --resume`、`query`，以及不触碰记忆服务的离线 `answer`、`eval` 与 `aggregate`。
- **实时终端进度与结构化日志**：`stderr` 提供不撕裂页面的 Rich 动态进度条（非 TTY 自动降级纯文本），`stdout` 保持纯净 JSON 输出，同步落盘脱敏 `logs/run.log` 与 `logs/events.jsonl`。

![MemBridge 系统架构](assets/architecture.svg)

---

## 支持的基准测试

| 基准 | 默认变体 | 原生题数 | 融合题数 | 协议与评分重点 |
|---|---:|---:|---:|---|
| **LoCoMo** | `locomo10` | 1,540 | 1,444 | 评测第 1–4 类（排除无标准答案的 Cat 5）；社区二元语义 `llm_judge` + 词袋 `f1` |
| **LongMemEval** | `s_cleaned` | 500 | 500 | 题型定制 Judge Prompt 与 `_abs` 拒答规则；原生报告同时保留题均与任务均分 |
| **BEAM** | `100k` | 400 | 280 | 按条拆分的细粒度 rubric 计分；`event_ordering` 对齐质量单列报告 |
| **MemBench** | `0_10k` | 3,400 | 1,600 | 选择题格式（`A`/`B`/`C`/`D` 选项），整 token `exact_match` 判分 |
| **HaluMem** | `medium` | 3,467 | 1,952 | 按 `after_session_id` 严格交错 `ingest -> retrieve`；评测 QA 子集及 `key_memory_points` |
| **合计** | — | **9,307** | **5,776** | 独立报告覆盖全量 9,307 题；融合报告按 5,776 道映射题等权汇聚为 6 类能力微平均 |

> 各基准的上游来源、已实现口径与边界差异见 [Benchmark 协议与调研记录](docs/research/benchmark-protocols.md)。

---

## 快速开始

需要 Python 3.11+、[uv](https://docs.astral.sh/uv/) 以及兼容 OpenAI Chat Completions 的模型接口。

### 1. 安装与配置模型

```bash
git clone https://github.com/zzp-elio/MemBridge.git
cd MemBridge
uv sync

cp .env.example .env
# 编辑 .env，填入 API_KEY、可选 BASE_URL 及 MODEL_NAME
```

执行无网络干跑检查，确认配置加载正常且密钥已脱敏（`***REDACTED***`）：

```bash
uv run membridge run -b beam --print-config
```

> 若从仓库目录之外运行，请追加 `--project-root /path/to/MemBridge` 指定项目根目录，以便读取 [`configs/application.yaml`](configs/application.yaml) 与 [`configs/suite.yaml`](configs/suite.yaml)。

### 2. 运行内置 12 题冒烟自检

`--smoke` 模式复用随代码分发的精简原始格式样例（`src/memory_benchmark/fixtures/smoke/data/`），无需提前下载外部大数据集。

```bash
# 终端 1：启动无额外依赖的本地最小内存参考服务
uv run python examples/memory_server.py --port 8000

# 终端 2：执行五基准 12 题 `--smoke` 联调（2 并发对话）
uv run membridge run \
  -b all \
  --smoke \
  -u http://127.0.0.1:8000 \
  --server-method reference-echo --server-version demo-v1 \
  -w 2 \
  --run-id smoke_demo_01
```

> **提示**：`examples/memory_server.py` 仅做内存字符串拼接以验证接口连通性，重启即失。在默认指标配置下，五基准 `--smoke` 会发出 14 次 `/ingest`、12 次 `/retrieve`、12 次 Answer 调用、13 次 JSON Judge 调用及若干 BEAM `event_ordering` 对齐判断（均调用 `.env` 所配 LLM）。结果写入 `outputs/smoke_demo_01__*` 与 `outputs/smoke_demo_01_aggregate.json`，且明确标记 `formal_eligible=false`（仅作连通性诊断）。

![离线冒烟终端实时进度示意图](assets/terminal-progress-smoke.svg)

*图为本地 echo 服务与离线 Stub LLM 跑通 `membridge run -b all --smoke -w 2` 的实测截屏（`score=0.0000`、`12/12` 已判分），用于展示 `stderr` Rich 多进度条、HaluMem 双进度协同刷新及 `stdout` JSON 通道分离，不代表任何真实记忆系统或模型准确率。*

---

## 接入你的记忆系统

被测 Memory Server 以独立 HTTP 服务（本地进程或 Docker 容器）运行，只需提供两个端点：

- `POST /ingest`：接收 `{ "isolation_key": str, "session": { "session_id", "session_time", "turns": [...] } }`，返回 `Result[None]`（`code: 200`）。需按 `isolation_key` 隔离存储空间，并对重复 `(isolation_key, session_id)` 批次保证幂等；
- `POST /retrieve`：接收 `{ "isolation_key": str, "query": str, "question_time": str | null }`，返回 `Result[{ "formatted_memory": str }]`。返回文本将直接注入统一的 `FrameworkAnswerReader` 作答。

![MemBridge 并发与时序因果模型](assets/execution-concurrency.svg)

- **最小参考实现**：[examples/memory_server.py](examples/memory_server.py)
- **容器化真实参考接入（Mem0 OSS 2.0.4 + Qdrant）**：[integrations/mem0/README.md](integrations/mem0/README.md) — 已在 `gpt-4o-mini` + `text-embedding-3-small`、`w=2` 条件下通过 5 基准 12 题 `--smoke` 端到端链路与持久化验证（仅作流程与容器接入验证，尚未执行全量 9,307 题正式评测）。
- **完整协议 JSON 示例、输出目录结构与 CLI 参数表**：见 [CLI 参数、协议与产物参考](docs/guide/cli-and-artifacts.md) 与 [流水线与并发实现指南](docs/guide/pipeline-and-concurrency.md)。

---

## 常见实验工作流

### 下载完整数据集

正式基准数据存放在 Git 忽略的 `data/` 目录（仅运行完整评测时需要）：

```bash
pip install -U huggingface_hub
hf auth login

# 按需下载指定基准，或去掉 --include 下载全量 ~5.6 GB
hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "locomo/**" --local-dir data
cd data && shasum -a 256 -c checksums.sha256
```

### 运行评测与分阶段复用

> 全套评测（`-b all`）涵盖 **9,307** 道原生题目（其中 **5,776** 题映射入融合报告）及对应的 LLM 调用开销；正式开跑前建议先用 `--smoke` 检验连通性与成本配置。

```bash
# 1. 运行单个基准全流程
uv run membridge run -b locomo -u http://127.0.0.1:8002 --server-method my-mem --server-version v1.0 -w 4 --run-id mymem_locomo_v1

# 2. 运行五基准完整套件并自动输出 outputs/mymem_suite_v1_aggregate.json
uv run membridge run -b all -u http://127.0.0.1:8002 --server-method my-mem --server-version v1.0 -w 4 --run-id mymem_suite_v1

# 3. 静态分阶段执行（支持 locomo / longmemeval / beam / membench；流式 halumem 禁用拆段）
uv run membridge ingest -b beam -u http://127.0.0.1:8002 --server-method my-mem --server-version v1.0 -w 4 --run-id mymem_beam_01
# 若阶段一中断且服务端支持持久化幂等，可显式从头重放（需要原 --run-id）：
uv run membridge ingest --resume -b beam -u http://127.0.0.1:8002 -w 4 --run-id mymem_beam_01
# 阶段二（复核完成状态后检索与作答，并自动继承阶段一系统声明）：
uv run membridge query -b beam -u http://127.0.0.1:8002 -w 4 --run-id mymem_beam_01
# 阶段三（0 次记忆服务调用，离线计算指标与原生报告）：
uv run membridge eval --run-dir outputs/mymem_beam_01 -w 4

# 4. 离线重答 / 更换指标重评（均不调用 Memory Server）
uv run membridge answer --run-dir outputs/mymem_beam_01 -w 4
uv run membridge eval --run-dir outputs/mymem_beam_01 --metrics llm_judge -w 4

# 5. 显式融合多份完整结果（必须满足套件覆盖率与协议一致性校验）
uv run membridge aggregate \
  --runs outputs/mymem_locomo outputs/mymem_longmemeval outputs/mymem_beam outputs/mymem_membench outputs/mymem_halumem \
  --output outputs/mymem_formal_fusion.json
```

---

## 六大能力融合维度总览

正式融合报告基于 [`configs/suite.yaml`](configs/suite.yaml) 从 5 个固定套件基准中遴选 **5,776** 道题目等权汇聚统计：

| 能力维度 | 典型评测题型分布 |
|---|---|
| **Factual Recall（事实召回）** | LoCoMo 单跳 (Cat 4)、LongMemEval 用户/助手事实、BEAM `information_extraction`、MemBench `simple`、HaluMem `Basic Fact Checking` |
| **Multi-Hop Synthesis（多跳综合）** | LoCoMo 多跳 (Cat 1)、LongMemEval `multi-session`、BEAM `multi_session_reasoning`、MemBench `aggregative`/`comparative`、HaluMem 多跳 |
| **Temporal & Ordering（时序与事件顺序）** | LoCoMo 时序 (Cat 2)、LongMemEval `temporal-reasoning`、BEAM `temporal_reasoning` 与 `event_ordering` |
| **Memory Update（记忆动态更新）** | LongMemEval / BEAM / MemBench / HaluMem 中发生过事实更新后仅以最新有效信息作答 |
| **Refusal & Boundary（拒答与边界识别）** | 对话从未提及事实的稳妥拒答（`_abs`、`abstention`、HaluMem `Memory Boundary`） |
| **Personalization（个性化偏好遵循）** | LongMemEval `single-session-preference`、BEAM `preference_following` |

未映射入融合报告的题型（如 LoCoMo Cat 3 开放常识推理、BEAM 摘要/指令遵循/矛盾消解、MemBench `highlevel`/`noisy`/`post_processing`、HaluMem `Memory Conflict`/`Generalization & Application`）完整保留在各基准独立原生报告中。详细计分规范见 [实验复用与报告统计指南](docs/guide/experiments-and-reporting.md)。

---

## 开发与离线测试

默认测试套件全部在本地离线运行（采用 Mock Provider、本地回环 HTTP 服务与确定性 LLM Stub），无需外部 API Key 或大数据集即可运行：

```bash
uv sync --group dev
uv run pytest -v

# 在独立隔离环境中验证 Mem0 OSS Wrapper (mem0ai==2.0.4)
uv run --isolated --no-project --with-requirements integrations/mem0/requirements.txt --with pytest python -m pytest -v integrations/mem0/test_app.py
```

延伸技术文档：
- [系统架构设计](docs/architecture.md)
- [技术指南目录](docs/guide/README.md) · [CLI 参数、协议与产物参考](docs/guide/cli-and-artifacts.md)
- [Benchmark 协议与调研记录](docs/research/benchmark-protocols.md) · [Mem0 参考接入调研](docs/research/mem0-integration.md)
- [测试索引与验证边界](docs/testing.md)

---

## 开源许可与上游数据声明

MemBridge 框架源代码依据 **Apache License 2.0** 协议开源（见 [LICENSE](LICENSE)）。

仓内 `src/memory_benchmark/fixtures/smoke/data/` 仅为极小规模结构验证冒烟样例；下载至 `data/` 目录的各基准完整数据集及原始实现继续适用各自上游仓库的原始许可条款：

| 上游基准 | 上游仓库 | 代码 / 数据集许可说明 |
|---|---|---|
| LoCoMo | [snap-research/locomo](https://github.com/snap-research/locomo) | **CC BY-NC 4.0**（限非商业用途） |
| LongMemEval | [xiaowu0162/LongMemEval](https://github.com/xiaowu0162/LongMemEval) | **MIT** |
| BEAM | [mohammadtaqi/BEAM](https://github.com/mohammadtaqi/BEAM) | **MIT** |
| MemBench | [import-myself/Membench](https://github.com/import-myself/Membench) | 仓库 README 徽章标注 **MIT**；数据集独立再分发授权未逐项单独核实 |
| HaluMem | [MemTensor/HaluMem](https://github.com/MemTensor/HaluMem) | **CC-BY-NC-ND 4.0**（非商业、禁止衍生分发） |
