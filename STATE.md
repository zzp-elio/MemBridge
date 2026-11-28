# MemBridge · STATE.md

> 项目状态唯一来源。卡片 frontmatter 与下表同步。任务完成状态不等同于独立审查通过。

## 当前焦点

- 已按 [决定 001](docs/decisions/001-refactor-contract.md)、[决定 002](docs/decisions/002-evaluation-fidelity-and-reuse.md) 与 [系统架构](docs/architecture.md) 完成 `task-001` 至 `task-005` 全部重构、审查返修与离线验证。
- 独立审查已通过 Task 005 主体；公开 README、架构与技术指南已整理。BEAM 上游 `llm_equivalence()` 经直接核实同样使用 `"yes" in response`，因此保留现有官方对齐判断逻辑，仅核查事件对齐调用异常的记录与冒烟退出状态，确有问题时做最小修复。
- 后续收口范围：只接入一个真实记忆系统并完成五基准固定 12 题冒烟测试；建议选 Mem0 开源版。暂不接入其他记忆系统，不执行全量评测。实际付费调用仍须用户明确授权。

## 任务表

- [task-001](docs/tasks/task-001.md) | done | 基线核对、开发规范与协议精简
- [task-002](docs/tasks/task-002.md) | done | 原生数据与评测协议、执行流水线重构
- [task-003](docs/tasks/task-003.md) | done | 实验产物、配置快照与融合评测
- [task-004](docs/tasks/task-004.md) | done | 固定冒烟集合、并发测试与文档收口
- [task-005](docs/tasks/task-005.md) | done | 独立审查返修、BEAM 官方评分与 CLI 文档完善

## 后续路线（尚未实施）

用户已明确收缩接入范围：MemBridge 的交付目标是一个可使用、可扩展的评测框架，而非覆盖所有记忆系统。只需提供一个真实接入示例并验证完整链路。推荐 Mem0 OSS 作为唯一参考接入；具体版本及模型配置待实施时核实。以下为顺序路线，不是已认领的任务卡；正式实施前按需建立任务卡并与任务表同步。

| 顺序 | 工作 | 状态 | 完成条件 |
|---|---|---|---|
| 1 | 最终小范围返修 | todo | 对照 BEAM 上游保留原 YES/NO 判断；核查对齐异常的记录、报告及冒烟退出状态，必要时局部修复；离线回归与独立审查通过 |
| 2 | Mem0 OSS 参考接入 | todo | 先核实本地 `third_party/methods/mem0-main/` 及既有接入经验；固定实际 SDK 版本或源码提交。通过薄 HTTP Wrapper 实现 `/ingest`、`/retrieve`，将 `isolation_key` 映射为独立记忆命名空间（如 `user_id`），保留说话人、可用时间信息，确保写入完成后可检索、批次幂等及隔离；使用真实记忆提取与检索，不以原文回显或关闭推理代替真实系统 |
| 3 | Mem0 独立 Docker 部署与接入文档 | todo | 提供可复现的启动、配置与停止方式；依赖固定、密钥通过环境变量配置、存储隔离和持久化明确；提供一个可参考的接入示例，优先 `integrations/mem0/`，不新增插件框架或复杂编排 |
| 4 | 真实端到端冒烟 | todo | 经用户明确授权后，启动真实 Mem0，使用真实记忆提取/embedding、Answer LLM 和 Judge LLM，执行 `uv run membridge run -b all --smoke`（补充实际 URL、方法、版本、run ID）；检查五基准 12 题全链路、HaluMem 交错时序、BEAM 逐 rubric 与事件排序、产物及诊断报告。允许错答和合法空记忆；协议/调用/解析/持久化失败须明确报告。记录实际配置、调用量、耗时、失败及限制，不以分数高低为通过条件 |
| 5 | 开源发布收口 | todo | 独立审查接入代码、全量离线 pytest、CI 与文档；公开 README 链接真实接入示例与脱敏的冒烟结果（仅在真实验证完成后），说明可复用方式和限制。版本/Release 由用户决定 |

范围边界：

- 不接入 MemoryOS、LightMem、SimpleMem、A-Mem 等其他系统；不构建统一 SDK、插件管理平台或多系统部署矩阵。
- 不要求跑 9,307 道全量真实题目，也不以比较各记忆系统准确率为交付目标；不自动启动付费调用。
- 不改变已确定的 HTTP 契约、评测协议、并发和融合架构。接入方依赖与评测框架依赖保持隔离；不将第三方整个源码或密钥提交到仓库。
- 可先用本地 fake/HTTP 契约测试验证 wrapper，再经授权进行真实测试；未跑的真实实验不标为完成。

## 当前技术决定

- [001](docs/decisions/001-refactor-contract.md)：本轮业务契约与工程边界；明确区分已确定规则与待查证上游细节。
- [002](docs/decisions/002-evaluation-fidelity-and-reuse.md)：恢复 BEAM 官方评分、明确实验复用与报告边界。

## 验证状态

已执行全套离线验证（`uv sync --group dev`、`uv lock --check`、`uv run pytest -v`：65 passed、0 failed、0 skipped；`uv run python scripts/check_tasks.py`：`Task consistency OK: 5 cards`；`git diff --check` 无空白错误），并基于本地真实 `data/` 核实五基准完整题目数（9,307 原生 / 5,776 融合）与 `question_set_sha256`、对照 `scipy.stats.kendalltau` 校验纯 Python Kendall $\tau_b$、完成本地 loopback HTTP 与 Fake OpenAI Stub 的 12 题五基准冒烟与 `Barrier` 并发回归；真实付费外部 LLM API、全量真实实验产物、外部真实 Memory Server（如 Mem0/LightMem 等）均未在本轮运行，不作虚构宣称。具体记录见各任务卡备注。

独立审查：代码提交 `0eab727` 的 [GitHub Actions](https://github.com/zzp-elio/MemBridge/actions/runs/46125478934) 成功，实际为 64 passed、1 skipped（缺少本地真实数据）。公开文档调整不改变业务代码。BEAM 官方解析逻辑已核实，保留现有实现；对齐调用异常处理尚待核查。
