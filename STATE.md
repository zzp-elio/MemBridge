# MemBridge · STATE.md

> 项目状态唯一来源。卡片 frontmatter 与下表同步。此文件是重构启动时的初始状态，不代表代码已修改或测试已通过。

## 当前焦点

- 原有 0.2.0 已具备五种 Adapter；本轮按 [重构契约](docs/decisions/001-refactor-contract.md) 与 [目标架构](docs/architecture.md) 完成 `task-001` 至 `task-004` 全部重构与离线回归。
- 当前默认不触发真实付费 LLM API 与真实 Memory Server Docker 适配。

## 任务表

- [task-001](docs/tasks/task-001.md) | done | 基线核对、开发规范与协议精简
- [task-002](docs/tasks/task-002.md) | done | 原生数据与评测协议、执行流水线重构
- [task-003](docs/tasks/task-003.md) | done | 实验产物、配置快照与融合评测
- [task-004](docs/tasks/task-004.md) | done | 固定冒烟集合、并发测试与文档收口

## 当前技术决定

- [001](docs/decisions/001-refactor-contract.md)：本轮业务契约与工程边界；明确区分已确定规则与待查证上游细节。

## 验证状态

已执行全量离线自动化测试（`uv run pytest -v`：56 passed）、任务一致性校验（`uv run python scripts/check_tasks.py`：`Task consistency OK: 4 cards`）、本地 `data/` 五基准全量/抽样离线加载，以及基于本地 loopback HTTP 与 Fake OpenAI Stub 的 12 题五基准冒烟与 `Barrier` 并发验证；真实付费外部 LLM API、全量真实实验产物及外部真实 Memory Server（如 Mem0/LightMem 等）均未在本轮运行，不作虚构宣称。具体记录见各任务卡备注。
