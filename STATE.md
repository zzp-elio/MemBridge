# MemBridge · STATE.md

> 项目状态唯一来源。卡片 frontmatter 与下表同步。此文件是重构启动时的初始状态，不代表代码已修改或测试已通过。

## 当前焦点

- 重构前参考基线：`74331c47e95072566596a3ea458ce69479e7dc94`（GitHub main）。本地可能有不同提交或未提交改动，开始前核对。
- 原有 0.2.0 已具备五种 Adapter、HTTP Provider、Answer Reader、Evaluator、并发 Runner 与 JSONL 产物；此前 GitHub Actions 显示通过，不代表当前工作树或真实全量实验已验。
- 用户曾接入 Mem0、MemoryOS、LightMem、SimpleMem、AMem 等，主要运行 LoCoMo；五个完整 Benchmark 并未全部验证。
- 本轮目标：回收工程掌控力，精简协议与模块，实现双模式评测、低成本复用与测试；不追求 AML 公共平台的功能。

## 任务表

- [task-001](docs/tasks/task-001.md) | todo | 基线核对、开发规范与协议精简
- [task-002](docs/tasks/task-002.md) | todo | 原生数据与评测协议、执行流水线重构
- [task-003](docs/tasks/task-003.md) | todo | 实验产物、配置快照与融合评测
- [task-004](docs/tasks/task-004.md) | todo | 固定冒烟集合、并发测试与文档收口

## 当前技术决定

- [001](docs/decisions/001-refactor-contract.md)：本轮业务契约与工程边界；明确区分已确定规则与待查证上游细节。

## 验证状态

尚未在本轮工作树执行测试、真实 HTTP 冒烟或正式评测。具体证据后续填入对应任务卡，不在这里重复长日志。
