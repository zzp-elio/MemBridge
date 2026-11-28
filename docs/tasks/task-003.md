---
id: task-003
title: 实验产物、配置快照与融合评测
status: todo
depends_on: [task-002]
created: 2026-11-28
---

开始前先读 AGENTS.md 和 STATE.md。

## 为什么做

全量重跑昂贵；当前 manifest 不足以证明独立实验可融合，且集中落盘可能在中断时丢失已完成工作。

## 参考的 OSS 实现

现有 storage/experiment_paths.py、runners/prediction.py 和 evaluation.py 的逐题 artifact 与统计函数；AML README 的同契约比较原则。无需为简单 JSONL 读写寻找新框架。

## 如何做（技术实现）

保留逐题公开问题、私有 gold、formatted_memory、实际 prompt、prediction、score、状态及效率数据。主线程单写入或原子分片，Conversation 完成即持久化；中断保留已完成数据，最终顺序确定。支持静态 ingest/query 复用核验与离线 answer/eval（实际配置另记），不承诺自动恢复外部服务。配置快照区分共享协议与各 profile 的有效配置，声明黑盒版本；固定 suite variant、数据/题集合与各主指标。实现独立报告（原生类别）及融合报告（六类题目等权）；`aggregate` 显式选择已有 run，验证覆盖、唯一性、配置及运行模式。`run -b all` 可顺序调度五套执行并生成融合报告，复用相同聚合函数。

详细业务约束见 [决定 001](../decisions/001-refactor-contract.md)。

## 要创建或修改的文件

storage/、runners/、新增轻量 reporting/（若必要）、configs/suite.yaml、CLI、tests 与文档。

## 验收标准

- [ ] 已完成 Conversation 在后续失败时仍可读；保存结果可离线重答或重评，不调用 Memory Server。
- [ ] 不同 benchmark 专属 Prompt 可处于同一共享协议；变更模型、评分规则、声明 memory 版本或数据范围时不错误复用。
- [ ] 用人工逐题分数断言 micro average、六类筛选、重复/缺失/拒判处理；不同题量不误用数据集均分。
- [ ] 正式聚合拒绝 smoke/mock/subset、未完成或不兼容输入；诊断报告明确覆盖率及 provisional；无需真实 API。

通用检查：`uv run pytest`（按卡选择定向/全量）、`uv run python scripts/check_tasks.py`、`git diff --check`。

## 不要做的事

不建数据库、自动实验发现、自动断点续跑平台；不把所有指标硬合成一个效率总分。

## 备注

- 本卡是用户已讨论方向的实施计划，尚未执行。若本地基线不同，以实际证据调整范围并记录。
- 验收时追加实际命令、结果、未验事项及关键取舍。
