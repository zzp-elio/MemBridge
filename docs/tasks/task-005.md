---
id: task-005
title: 独立审查返修、BEAM 官方评分与 CLI 文档完善
status: done
depends_on: [task-004]
created: 2026-11-28
---

开始前先读 AGENTS.md 和 STATE.md。

## 为什么做

独立审查基线 ed0e699 发现 CI 缺少 BEAM 依赖（[实际日志](https://github.com/zzp-elio/MemBridge/actions/runs/46119791827)：3 failed, 52 passed, 1 skipped），以及融合与静态复用的一致性缺口。用户进一步明确恢复 BEAM 官方评分方式、简化独立报告，并要求按实际场景完善 CLI 使用说明。本卡已获用户授权，属于集中返修，不是新一轮全面重构。

## 参考的 OSS 实现

- 本地 third_party/benchmarks/BEAM/ 官方实现（先核对版本、compute_metrics.py、prompts.py、event_ordering 及实际评分聚合路径）；参考 docs/research/benchmark-protocols.md，但不要将旧调研记录替代源码验证。
- 当前 MemBridge 的 provider、runner、reporting、fixture 与 pytest 实现。常规 Python 集合/哈希校验不需要额外 OSS 调研。

## 如何做（技术实现）

以 [决定 002](../decisions/002-evaluation-fidelity-and-reuse.md) 为准，先独立核实审查发现，再做最小合理修改。

1. 将 datasets 纳入普通依赖，更新 uv.lock，确保干净环境默认安装后可运行五基准离线测试。缺少真实 data/ 的合理 skip 保留。
2. 正式融合验证固定 suite 的数据版本/题池身份和预期题数；核对公开问题、预测、逐题分数 ID 集合、重复 ID、记录数量和实际预测文件 SHA256，拒绝缺失或陈旧成绩；基于真实评分状态拒绝未裁决/评分失败。保持 micro average。诊断结果清楚标明 provisional；不要通过放宽正式校验让小型合成 fixture 冒充固定正式套件。兼容性检查应比较实际生效的非密钥模型及评分协议（含 evaluator mode、Judge endpoint 和 prompt 等语义字段），不是只比较文件中的自我声明；数据指纹不得只检查是否存在。使用简单本地校验，无需防篡改平台。
3. 静态 ingest/query 核对原 ingest 已完成、数据与隔离空间一致，指纹覆盖实际历史消息、时间、题目与选项；Query 继承原 Memory Server 声明，显式方法/版本冲突拒绝，URL 变化仅提醒。正式融合拒绝 undeclared 方法或版本/配置标识。用户负责远端存储状态。保留显式阶段命令，不新增握手、身份探测、恢复机制。HaluMem 仍禁止拆分 ingest/query。
4. 原生报告仅输出原生题型和指标分数，逐题保留 capability，六类能力分数集中在 fusion。不要删除原生题目。
5. 恢复 BEAM 官方逐 rubric 判分及按题汇总，保存各 rubric 结果、理由和异常状态；event_ordering 额外指标按官方源码真实口径实现并说明主分关系，不能擅自将不同指标混成一个分数。融合仍按题等权。更新 Judge prompt、评分模式/协议标识和旧结果兼容检查，补充多 rubric 与 event_ordering 回归测试；重新核算 smoke Judge 调用次数。保持现有其他 Benchmark 语义，已知差异如实记录。
6. 中英文 README 以使用场景组织可复制的完整示例：安装与 .env、参考 Memory Server、全套固定 smoke、单基准和 all、并发和小规模限制、静态 ingest/query/eval、离线 answer/eval、显式 aggregate。逐项说明前置条件、输出目录、API 调用边界、覆盖/重评语义、HaluMem 例外以及用户负责远端持久化。run -b all 不自动跳过历史实验。同步 guide、testing、研究记录及架构文档中受影响部分。
7. AGENTS.md 补充长期原则：尊重官方评测语义（明确授权的例外须记录）；用户负责实验编排，框架执行与必要校验。不要改写决定 001 的历史正文。

## 要创建或修改的文件

pyproject.toml、uv.lock、必要的 CI 配置；现有 core、runner、reporting、evaluator、CLI、benchmark profile、suite、tests 及 smoke fixtures（仅必要改动）；README.md、README_zh.md、AGENTS.md、docs/guide/、docs/testing.md、docs/research/benchmark-protocols.md、受影响架构说明、STATE.md、本卡。

## 验收标准

- [x] 干净默认安装能够运行 BEAM 和全套离线 smoke；CI 依赖修复，记录实际结果。
- [x] 正式聚合拒绝漏题、重复题、固定题池不符、陈旧预测哈希、未完成或协议不一致；诊断模式不会冒充正式成绩。
- [x] Query 拒绝未完成 ingest、数据变化或声明冲突；继承原声明，URL 变化仅提示；无新增远端身份接口。
- [x] 独立报告无六类能力分数，融合仍可按逐题记录正确统计。
- [x] BEAM 多 rubric 与 event_ordering 按官方源码核实实现，测试证明实际调用/评分/聚合行为；更新 smoke 预算和协议差异记录。
- [x] 中英文 README 真实命令示例可理解且与当前 CLI 一致，相关技术文档同步。
- [x] 运行 uv run pytest、uv run python scripts/check_tasks.py、git diff --check，报告真实通过/失败/跳过和未验证项。

## 不要做的事

不重新设计并发架构，不新增 Coordinator、数据库、实验状态机、自动搜索/恢复/跳过、身份握手或额外服务；不修改真实 data/、third_party/、.env 或既有实验产物；不执行付费 API、全量真实评测或未经授权的 push。不要机械照搬审查意见中的实现建议；若实际证据不同，记录原因。

## 备注

- 用户已明确批准本卡范围。开始实施时同步 STATE 与卡片为 doing，完成后才标 done。
- 审查者仅核实 GitHub 源码、CI 日志和本地开发者报告，未独立运行真实数据或读取本地 BEAM 上游源码；实施者须自行复核，勿将审查意见当作已验证实现。
- 实施核实记录（2026-11-28）：
  - **CI 依赖根因**：`.github/workflows/tests.yml` 执行 `uv sync --group dev && uv run pytest -q`，此前 `datasets>=2.0` 仅放在 `[project.optional-dependencies].beam`；已移入默认 `[project].dependencies` 并刷新 `uv.lock`，通过 `uv sync --group dev` 与 `uv lock --check`。远端 GitHub Actions 需待用户授权推送后实际触发验证。
  - **BEAM 上游源码核实**（`third_party/benchmarks/BEAM/` commit `3e12035532eb85768f1a7cd779832b650c4b2ef9`：`src/evaluation/compute_metrics.py`、`run_evaluation.py`、`report_results.py`、`src/prompts.py:11547-11617`）：确认全部 10 项能力对 `rubric: list[str]` 逐条调用 `unified_llm_judge_base_prompt` 输出 `{"score": 1.0|0.5|0.0, "reason": ...}` 求均值 `llm_judge_score`；`event_ordering` 同时计算 `align_with_llm` + P/R/F1 + Kendall `tau_norm` + `final_score`（上游 `report_results.py` 表格展示 `tau_norm`）。MemBridge 已恢复逐条 rubric 评判并按纯 Python 实现 Kendall $\tau_b$（经与 `scipy.stats.kendalltau` 对照一致，免除新增 `scipy` 运行依赖），`event_ordering_metrics` 单独输出而不改写 `overall_score` 或融合逐题等权权重；smoke 固定预算更新为 12 Answer + 13 JSON Judge（含 BEAM 4 条 rubric）+ 按非空回答行数执行的 `event_ordering` 等价对齐调用。
  - **融合与复用加固**：已实测本地 `data/` 五套完整题池写入 `configs/suite.yaml`（9,307 原生题 / 5,776 融合题及重算含 `options` 的 `expected_question_set_sha256`），正式 `aggregate` 拒绝 `undeclared`、缺损/重复/`public_questions` SHA 不符、磁盘预测 SHA 陈旧、`per_rubric`/`compute_event_ordering`/有效配置不一致输入（测试用独立 `suite_path` 覆盖完整逻辑而不放宽默认 `configs/suite.yaml`）；静态 `query` 校对 `dataset_sha256`（含 Session/Turn 内容与时间及 Question/options）、继承省略声明、拒绝显式冲突并对 `--server-url` 变更向 `stderr` 告警。
  - **未验证边界**：未运行真实付费 LLM API 全量评测、未启动真实外部 Memory Server Docker 容器，且未执行未经授权的 `git push`（远端 CI 结果待推送后观察）。
