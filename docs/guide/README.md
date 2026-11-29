# MemBridge 技术指南

> 本指南基于仓库实际源码与测试编写，面向希望理解实现原理或贡献代码的开发者。

## 阅读导航

1. [数据模型与 HTTP 黑盒协议](data-and-protocol.md) — 原生数据如何保留全量题型、公开输入与评分依据分离、`speaker`/时间锚点规则、HTTP 白名单与幂等/重试边界。
2. [执行流水线、流式因果与并发调度](pipeline-and-concurrency.md) — 静态 vs 流式调度、`ThreadPoolExecutor` 与单写方落盘边界、Answer 上下文限制、Dual-Schema Judge 与 `stderr` 实时进度。
3. [实验产物、兼容性校验与双模式统计](experiments-and-reporting.md) — 分层配置快照、离线 `answer`/`eval`、原生报告 vs 6 类全题池 micro average 与兼容性校验。
4. [CLI 参数、HTTP 协议与实验产物参考](cli-and-artifacts.md) — 完整 HTTP 请求/响应 JSON 示例、`outputs/<run_id>/` 目录布局、终端日志规范与 CLI 参数总表。

## 系统全貌（实际源码结构）

```mermaid
flowchart LR
    CLI["CLI: __main__.py<br/>run / ingest / query / answer / eval / aggregate"] --> CFG["配置层: core/config.py<br/>configs/application.yaml + benchmarks/*.yaml + suite.yaml"]
    CLI --> AD["数据适配: benchmark_adapters/<br/>5 Benchmark -> Dataset"]
    AD --> RUN["预测运行: runners/prediction.py<br/>Conversation 并发 / 主线程落盘"]
    RUN <-->|"/ingest, /retrieve JSON 白名单"| HTTP["provider_protocol.py<br/>HttpMemoryProvider / MockMemoryProvider"]
    RUN --> READ["答题层: readers/answer.py<br/>FrameworkAnswerReader"]
    RUN --> ART["artifacts JSONL + manifest.json<br/>公开题目与私有 gold 分别保存"]
    ART --> EV["评测运行: runners/evaluation.py<br/>ExactMatch / F1 / LLMJudgeEvaluator"]
    EV --> REP["报告层: reporting/<br/>native.py 原生报告 & fusion.py 6 类融合"]
```

## 相关设计文档

- 评测业务契约与工程边界：[决定 001](../decisions/001-refactor-contract.md)
- 上游评分协议及差异：[Benchmark 协议审计](../research/benchmark-protocols.md)
- 测试策略与固定冒烟说明：[测试文档](../testing.md)
