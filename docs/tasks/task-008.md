---
id: task-008
title: 授权真实端到端冒烟与开源发布收口
status: done
depends_on: [task-007]
created: 2026-11-29
---

开始前先读 AGENTS.md 和 STATE.md。

## 为什么做

在完成离线契约测试与容器部署封装后，仍需在用户明确授权真实 API 开销的前提下，用真实的 Mem0 Docker 容器（真实 LLM 记忆提取 + 真实 Embedding + 真实 Qdrant）与真实的 Answer/Judge LLM 跑通一次完整的五基准 12 题 `--smoke`，验证全链路端到端无协议、并发或持久化故障，并据此完成开源发布的文档收口与最终审查准备。

## 参考的 OSS 实现

- 已冻结交付边界（[STATE.md](../../STATE.md)）与固定 `--smoke` 清单（[docs/testing.md](../testing.md)）。
- 仓库 `integrations/mem0/README.md`、`README.md`、`README_zh.md`。

## 如何做（技术实现）

1. **前置授权门禁（必须满足后才发起付费调用）**：
   - 开始真实容器评测前，向用户确认 `.env` 中实际使用的模型（Mem0 提取模型、Embedding 模型、Answer/Judge LLM）、预计 API 调用预算（5 基准 12 题冒烟约 12 Answer + 13 JSON Judge + BEAM `event_ordering` 对齐调用 + 14 个 Session 写入所触发的 Mem0 提取/Embedding 调用（内部调用量按实际实现估算，不保证每 Session 仅一次））并获得明确授权。
2. **真实端到端 5 基准 12 题 `--smoke` 验证**：
   - 启动 `integrations/mem0/docker-compose.yml`（使用全新 run ID；如需重置，须同步清理记忆与成功记录，且不得清理用户已有实验数据）。
   - 执行真实冒烟：
     `uv run membridge run -b all --smoke -u http://127.0.0.1:8002 --server-method mem0 --server-version 2.0.4-oss -w 2 --run-id <verified_smoke_run_id>`
   - 检查输出产物与终端报告：
     - 确认 LoCoMo、LongMemEval、BEAM（逐条 rubric 与 `event_ordering_metrics`）、MemBench、HaluMem（严格 `after_session_id` 交错）全部写入、检索、答题、评分与落盘；
     - 允许存在合法错答、合法空记忆或 `UNDECIDABLE`，但不允许未察觉的 HTTP 错误、协议解析失败、SILENT `JUDGE_ERROR` 或异常 `event_ordering_error_count`；检查 Mem0 容器日志中可能被 SDK 内部捕获的提取/Embedding/存储异常，不以合法空记忆等同于错误，也不把仅 HTTP 成功当作真实写入无误；
     - 验证产物不泄露 `.env` 密钥，`manifest.json` 正确标记 `is_smoke=true`、`formal_eligible=false`，且该实验目录不会被提交到 Git。
3. **发布收口与文档同步**：
   - 在 `docs/research/mem0-integration.md` 与本卡备注如实记录脱敏后的真实冒烟摘要（使用模型、版本号、并发 `w=2`、总耗时、可观测 token/延迟摘要、失败/限制项，不以分数高低作为优劣结论）。
   - 更新 `README.md`、`README_zh.md` 与 `docs/testing.md`，补充指向 `integrations/mem0/` 的真实参考接入入口与脱敏后的真实验证边界说明。
   - 执行末卡全量离线回归：`uv sync --group dev`、`uv lock --check`、`uv run pytest -v`、`uv run python scripts/check_tasks.py`、`git diff --check`，确保所有代码与文档无过期链接、无敏感信息、工作树干净可控。

## 要创建或修改的文件

- `docs/research/mem0-integration.md`、`docs/testing.md`
- `README.md`、`README_zh.md`
- `STATE.md`、本卡

## 验收标准

- [x] 已获用户明确授权才执行真实 API 冒烟，并在独立卷/新 `run-id` 下完成 `run -b all --smoke`。
- [x] 核实 5 基准 12 题全链路 `manifest.json`、逐题产物、BEAM rubric/`event_ordering_metrics`、HaluMem 交错、效率指标及诊断聚合报告均真实完整且无密钥泄露。
- [x] 中英文 README、测试说明与调研记录如实反映 `integrations/mem0/` 用法、真实冒烟配置及未验证范围（明确未做全量 9,307 题或跨系统排行榜）。
- [x] 全量离线回归 `uv run pytest -v`、`uv run python scripts/check_tasks.py` 与 `git diff --check` 通过。

## 不要做的事

未经用户再次明确授权不执行真实付费 API 调用；不执行 9,307 题全量基准实验；不将真实输出目录 `outputs/`、`integrations/mem0/data/` 或 `.env` 纳入 Git；不未经用户指示执行 `git push` 或打 Release tag。

## 备注

- 本卡为 `todo`，依赖 task-007 完成及用户对真实付费调用的另行显式授权；当前授权仅覆盖前两卡的离线实施与容器验证。
- 实施与真实验证记录（2026-11-29）：
  - **授权前提与运行配置**：获得用户明确授权执行真实付费 `--smoke` 并确认网关 `https://api.openlux.ai/v1` 已开通 `text-embedding-3-small`。创建本地 `integrations/mem0/.env`（不入仓）并在清零测试卷后启动 `qdrant/qdrant:v1.15.3` + `mem0-mem0` 双容器至 `healthy`；配置为 Mem0 LLM / Answer LLM / Judge LLM = `gpt-4o-mini`、Embedding = `text-embedding-3-small`（1536 维）、并发 `-w 2`。
  - **真实冒烟执行与产物核查**：执行 `uv run membridge run -b all --smoke -u http://127.0.0.1:8002 --server-method mem0 --server-version 2.0.4-oss -w 2 --run-id smoke_mem0_v204_20261129`，退出码 `0`，耗时 `2m35.50s`（155.50s）。`docker compose logs mem0` 共 70 行，无 `ERROR` / `Exception` 或 SDK 内部吞错（仅 1 条 `qdrant_client 1.20.0` vs `1.15.3` 小版本兼容提示）；Qdrant 实际写入 `15` 条记忆点（`membridge_mem0`）和 `30` 条实体点（`membridge_mem0_entities`），`/app/data/ingest_state.db` 持久化 `14` 条成功记录、`/app/data/history.db` 含 `15` 条记录。
  - **报告与安全检查**：5 基准 12 题全部完成且覆盖率 `100%`（`judge_error_count=0`、`undecidable_count=0`、`missing_prediction_count=0`、`formal_eligible=false`、`provisional=true`、`overall_micro_score=0.7917` 仅作 12 题链路诊断，不作准确率比较）；Answer LLM 总消耗 `2,369` tokens（`2,216` prompt + `153` completion）；HaluMem `s1->q1` / `s2->q1` 交错、`longmemeval` 知识更新与拒答、BEAM 逐条 rubric 及独立 `event_ordering_metrics` 全部真实生效，全部产物与容器日志均经校验无密钥泄露；验收后已 `docker compose down` 停止测试容器。
  - **发布收口与全量回归**：同步更新 [mem0-integration.md](../research/mem0-integration.md)、[testing.md](../testing.md)、[README.md](../../README.md) 与 [README_zh.md](../../README_zh.md)，并在本卡收尾复跑 `uv sync --group dev`、`uv lock --check`、`uv run pytest -v`、隔离环境 `integrations/mem0/test_app.py`、`uv run python scripts/check_tasks.py` 与 `git diff --check`。全量 9,307 题评测与版本 Release 由用户自主决定，未推送远端。
