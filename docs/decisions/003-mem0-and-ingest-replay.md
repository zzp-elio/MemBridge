# 003 · Mem0 最小接入与静态 Ingest 重发恢复

- 状态：已采纳，待实施
- 日期：2026-11-29
- 补充决定 001、002；仅增加用户显式触发的静态 ingest 恢复，不改变评测协议及其他命令的复用边界。

## 决定

1. 只接入 Mem0 OSS 2.0.4（实施时核实实际发行包与本地参考源码一致），独立 HTTP Wrapper + Docker Compose / Qdrant。MemBridge 仍一次发送一个完整 Session；参考 Wrapper 将转换后的整个消息列表一次交给 Memory.add(infer=True)，不自行分块、不修改 Mem0 内部记忆机制或 Prompt。具名 speaker 映射为 user 并保留姓名在 content；标准 user/assistant 保持角色。每轮有效时间优先 turn_time、其次 session_time，非空时作为正文前缀；不以记忆 created_at 冒充历史事件时间。
2. Mem0 Wrapper 使用独立持久 SQLite 成功记录表，联合主键 (isolation_key, session_id)。同一隔离空间内用简单锁覆盖查询、调用 add 和登记；成功返回后才登记并提交，然后响应 HTTP/Result 200。已登记批次直接返回 code=200、message="already processed"、data=null、实际 latency_ms，不再调用 SDK。isolation_key 已包含 Run ID 与 Conversation ID；无需另传 Run ID。不同实验使用不同 Run ID。正常传播 SDK 抛出的异常；失败不登记成功记录，不对 Mem0 内部方法做 Monkey Patch，不将合法空结果当作失败。真实冒烟检查 Mem0 日志中是否有内部吞掉的异常。
3. 用户显式执行 `membridge ingest --resume` 时，从头按原数据顺序重发所有 Session，包括已经完成的 Conversation；服务端负责跳过成功批次。只适用静态 Benchmark 的未完成独立 ingest，要求原 Run ID、现有有效 manifest、同一 benchmark/variant/数据范围和完整数据指纹、同一服务声明及隔离空间、未改变的远端记忆和幂等记录。声明省略时继承、冲突拒绝；URL 变化提示并由用户确认实际存储一致。必须由用户确认服务端支持持久幂等且可以安全重发；不自动推断远端状态，不新增握手、断点查询或客户端 Session 状态表。拒绝完成的 ingest、已有 query/answer/eval 等后续阶段的目录、非 ingest 来源及无法核实身份的目录。HaluMem 正常流式评测不变，不支持 resume；run/query/answer/eval/aggregate 不新增 resume。沿用现有失败隔离和有限重试，失败仍显式返回非零，不因支持 resume 就全局开启歧义写入重试。
4. 这是基于成功记录的轻量重发，不是严格 exactly-once。SDK 写入与成功表登记之间非原子，失败或断电可能留下未登记的部分写入；不保证自动修复、回滚或清理。若不能确认失败批次可安全重放，用户应使用新 Run ID 或由服务端恢复干净状态后再执行。数据卷中的记忆与成功记录必须一同保留或重置；不能仅保留其中一方。恢复的请求耗时包含去重响应，不视为全新写入性能。
5. 只要求五基准固定 12 题的真实冒烟（需另行授权），不执行全量评测、不扩展多系统支持。/health 只用于参考容器就绪检查，并非 MemBridge 必选协议。

## 实施

见 [task-006](../tasks/task-006.md)、[task-007](../tasks/task-007.md)、[task-008](../tasks/task-008.md)。公开使用文档在实际实现和测试后同步，未实现的功能不提前宣称可用。
