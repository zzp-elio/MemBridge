# MemBridge · STATE.md

> 项目状态唯一来源。卡片 frontmatter 与下表同步。任务完成状态不等同于独立审查通过。

## 当前焦点

- 已按 [决定 001](docs/decisions/001-refactor-contract.md)、[决定 002](docs/decisions/002-evaluation-fidelity-and-reuse.md) 与 [系统架构](docs/architecture.md) 完成 `task-001` 至 `task-005` 全部重构、审查返修与离线验证。
- 独立审查已通过 Task 005 主体；公开 README、架构与技术指南已整理。剩余小范围修复：BEAM 事件对齐 YES/NO 严格解析及冒烟对齐异常退出状态。
- 当前默认不触发真实付费 LLM API 与真实 Memory Server Docker 适配。

## 任务表

- [task-001](docs/tasks/task-001.md) | done | 基线核对、开发规范与协议精简
- [task-002](docs/tasks/task-002.md) | done | 原生数据与评测协议、执行流水线重构
- [task-003](docs/tasks/task-003.md) | done | 实验产物、配置快照与融合评测
- [task-004](docs/tasks/task-004.md) | done | 固定冒烟集合、并发测试与文档收口
- [task-005](docs/tasks/task-005.md) | done | 独立审查返修、BEAM 官方评分与 CLI 文档完善

## 当前技术决定

- [001](docs/decisions/001-refactor-contract.md)：本轮业务契约与工程边界；明确区分已确定规则与待查证上游细节。
- [002](docs/decisions/002-evaluation-fidelity-and-reuse.md)：恢复 BEAM 官方评分、明确实验复用与报告边界。

## 验证状态

已执行全套离线验证（`uv sync --group dev`、`uv lock --check`、`uv run pytest -v`：65 passed、0 failed、0 skipped；`uv run python scripts/check_tasks.py`：`Task consistency OK: 5 cards`；`git diff --check` 无空白错误），并基于本地真实 `data/` 核实五基准完整题目数（9,307 原生 / 5,776 融合）与 `question_set_sha256`、对照 `scipy.stats.kendalltau` 校验纯 Python Kendall $\tau_b$、完成本地 loopback HTTP 与 Fake OpenAI Stub 的 12 题五基准冒烟与 `Barrier` 并发回归；真实付费外部 LLM API、全量真实实验产物、外部真实 Memory Server（如 Mem0/LightMem 等）均未在本轮运行，不作虚构宣称。具体记录见各任务卡备注。

独立审查：代码提交 `0eab727` 的 [GitHub Actions](https://github.com/zzp-elio/MemBridge/actions/runs/46125478934) 成功，实际为 64 passed、1 skipped（缺少本地真实数据）。公开文档调整不改变业务代码；事件对齐修复尚未实施。
