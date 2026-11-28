# MemBridge · AGENTS.md

> 静态核心：产品定位、需求、规范和开发方式。全局目标架构见 [docs/architecture.md](docs/architecture.md)；当前进度只看 `STATE.md`；技术决定见 `docs/decisions/`；任务执行见 `docs/tasks/`。

## 1. 产品定位

MemBridge 是面向 AI Agent 长期记忆系统的轻量级本地 CLI 评测框架，而不是记忆系统或公共排行榜。核心价值是控制实验变量：同一 Benchmark、同一评测协议下，所有被测记忆系统使用相同的答题模型、Answer Prompt、评分规则与 Judge 配置。记忆系统为独立黑盒 HTTP 服务，只负责接收历史和返回记忆；MemBridge 负责答题、评分和报告。不同 Benchmark 可以遵循各自的原始评测协议。

## 2. 产品需求

1. 支持 LoCoMo、LongMemEval、BEAM、MemBench、HaluMem 的独立评测及融合评测。独立评测保留原生题型与评分规则；融合报告按六类能力筛选、题目等权统计。
2. 被测方实现 `/ingest` 和 `/retrieve`，使用 Session 批次传输、自由 speaker 和 `formatted_memory` 字符串。MemBridge 不限制内部提取、检索、压缩或 embedding 算法；远程 Memory Server 的运行运维、数据持久化与显式服务声明由用户负责，客户端不做状态探测或自动恢复。
3. Conversation 级并发，同一隔离空间内按数据原始时序串行执行；流式任务严格按 Session 与 Question 的原始时序交错。
4. 静态任务可分阶段执行；已检索记忆、已生成答案及逐题评分可复用，降低 API 成本。实验步骤编排由用户显式控制，框架仅在本地数据集/题目指纹与配置声明一致时允许阶段复用。只有同一实验协议且覆盖完整固定套件的结果可形成正式融合报告。
5. 准确性和效率分别报告。统计返回记忆 token、请求耗时等可观测指标，不虚构内部计算成本。
6. 极小固定样本的真实冒烟测试与零外部 API 的自动化测试；测试通过不要求答题正确。
7. 兼容 OpenAI Chat Completions API 的可配置模型，不绑定具体供应商。密钥不入仓、不入日志或产物。

## 3. 代码与工程规则

- Python 3.11+，uv 管理，pytest；保留已有适用依赖。优先普通函数、清晰类型和明确数据流，不为将来可能需求建立额外抽象。中文注释重点解释原因，公开接口有类型标注。
- 尊重并忠实实现各 Benchmark 官方评测语义，已授权的差异、边界与例外须在 `docs/decisions/` 或 `docs/research/benchmark-protocols.md` 中明确记录。
- 不引入 Web 平台、Coordinator 服务、数据库、事件总线、任务状态机、插件平台或分布式调度；不把 PalBot 的运行架构迁入 MemBridge。
- 先读现有实现和测试再改；能局部重构就不重写。可以删除已退役接口和兼容分支，必须同步调用方、测试、示例与文档。不得用放宽断言、mock 正式入口等方式掩盖缺陷。
- 默认测试不得访问外部网络或使用真实 API；本地 loopback HTTP 测试允许。真实冒烟、完整评测或高成本调用需用户另行明确授权。不得修改真实数据集、已有实验产物或本地 `.env`。
- 用户未要求时不 push、不合并、不部署。先检查工作树，保留用户未提交修改；不要清理、reset 或覆盖无关文件。

## 4. 文档与任务约定

- `AGENTS.md`：静态产品要求与规范；[docs/architecture.md](docs/architecture.md)：全局目标架构与模块边界；`STATE.md`：当前焦点、任务状态、真实验证边界。
- `docs/tasks/task-NNN.md`：任务卡，frontmatter 包含 id/title/status/depends_on/created；状态 todo/doing/done/blocked。正文首句“开始前先读 AGENTS.md 和 STATE.md。”；固定章节：为什么做、参考的 OSS 实现、如何做（技术实现）、要创建或修改的文件、验收标准、不要做的事、备注。
- `docs/decisions/`：技术决定，编号递增；已采纳正文不覆写，变更另写决定并标注替代关系。`docs/research/`：可核查的调研证据，区分事实、推断、未验证。`docs/guide/`：面向人类的实现讲解，以实际代码为准。`docs/testing.md`：测试入口、真实覆盖和限制。
- 任务开始前读本文件、[docs/architecture.md](docs/architecture.md)、STATE、当前卡及关联决定；检查设计是否符合目标。复杂或影响评测语义的设计先查上游官方实现/适用 OSS，记录版本、文件与证据；无需为简单改名或常规 Python 写法硬找 OSS。
- 一次一张卡，依赖 done 后才认领。动手前同步卡片和 STATE 为 doing；逐条验收后再设 done，无法验证的内容明确记录，真正阻塞则设 blocked。完成卡只追加备注，避免改写历史。
- 本轮用户已授权下列重构任务连续执行，不需要每张卡重新等审批；新增产品功能、改变已定评测语义、真实付费实验、远程 push 等不在授权内。遇到重大歧义先记录并询问；可独立完成其他无冲突工作。可在卡中补充合理的文件改动及理由，不机械照搬建议目录。
- 每张卡收尾运行对应测试、`python scripts/check_tasks.py`（或 `uv run python ...`）、`git diff --check`。报告真实结果、跳过项、限制、未验内容。全量离线测试在末卡执行。提交按本地用户指示，默认不推送。
