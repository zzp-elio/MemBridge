# 001 · MemBridge 重构业务契约

- 状态：已采纳的业务方向；下文标注“建议/待核”的细节仍需核实。
- 日期：2026-11-28

## 背景

不同记忆方法使用不同答题/裁判 Prompt，结果难以横向比较；全量评测成本高。旧版重构仍存在前置删题、流式分阶段冲突、Coordinator 遗留、重复参数与实验复用不足。目标是轻量 CLI，不追求新论文或公共平台。

## 1. HTTP 黑盒协议

保留 `POST /ingest`、`POST /retrieve`，由 CLI 主动控制评测节奏。单次 ingest 为有意义的 Session 边界内有序消息列表，不允许评测端拆成逐 Turn 请求；服务端自行选择逐条、整体或积累处理。

```json
{"isolation_key":"run01_conv01","session":{"session_id":"s1","session_time":"2026-01-01T10:00:00","turns":[{"turn_id":"t1","speaker":"Caroline","content":"I live in Beijing.","turn_time":null},{"turn_id":"t2","speaker":"Melanie","content":"Nice!","turn_time":null}]}}
```

- `isolation_key` 隔离整个 Conversation，不是单个 speaker；同一实验跨 Benchmark 必须不碰撞，跨实验亦不得污染。`session_id` 与 `turn_id` 在各自约定作用域稳定且唯一。
- `speaker` 是字符串，LoCoMo 保留具体人名；明确的 user/assistant（源 agent 可规范为 assistant）保留角色语义。禁止将 LoCoMo 任意一方伪装成 assistant。不要传 `normalized_role`。
- `session_time`、`turn_time` 允许 null，不捏造日期或时区；有 Turn 时间优先，否则参考 Session 时间。保留有意义的原始消息内容；LoCoMo 图像 caption 可内联文本，不做真正图像传输。内部可留来源字段但 HTTP 显式白名单，不传 `metadata`、`private_metadata`、`images`、重复 start/end 字段等。若去掉 images 会丢掉原始题目所需证据，明确记录并修正文本化策略而非静默丢弃。
- 推荐用 `(isolation_key, session_id)` 作为幂等键，去掉重复传输的 idempotency_key 和请求头；文档要求相同批次重试不重复写入。若服务端不满足幂等，不应盲目重试可能已提交的写入。有限网络重试、超时和失败语义明确。
- `is_last_session` 默认移除：成功返回应使当期信息可供后续检索，不假设用户历史已经结束。用户曾接入多种记忆服务但其接入代码未获核实；检查工作树真实依赖。如有必要的收口行为，说明证据与影响并反馈，不凭空创造 finish API。

```json
{"isolation_key":"run01_conv01","query":"Where does Caroline live?","question_time":null}
```

Retrieve 不传 `top_k`、`question_id`、metadata、题型、选项、答案或证据标注；选择题选项由 Answer Reader 使用。内部 question ID 仍用于结果关联。保留 `Result<T>`：成功 ingest 返回 `{"code":200,"message":"ok","data":null,"latency_ms":125.6}`；成功 retrieve 返回 `{"code":200,"message":"ok","data":{"formatted_memory":"..."},"latency_ms":36.2}`。空字符串是合法空记忆，缺失/非字符串是协议错误；不把客户端延迟冒充服务端延迟，缺失时 null。HTTP 和业务错误都明确传播。

不强制 Top-K 或统一记忆 Token 上限，返回字符串的表达方式由记忆系统决定。记录长度及真实 Answer API usage（如有）。模型上下文物理上限必须有明确处理：首版建议显式标记超限失败，不静默裁剪或伪造结果；若选择裁剪须另行记录评测协议与原文长度。

## 2. 数据与评测语义

五个 Adapter 保持原生数据与原生 category；公开 Question 与私有 gold 隔离。删除 base.load 中强制 `retain_scored_cohort` 筛选，另查各 Adapter 自己的过滤（如 LoCoMo adversarial）和 evaluator 跳过规则。独立评测按核实后的官方口径决定纳入范围、答案和原生指标；不得为了映射六类随意删题，也不承诺当前代码已复现所有原始任务。对于 HaluMem 当前仅覆盖 QA 任务而非全部官方子任务，明确报告范围，不扩展为新产品。

优先遵循上游官方 Answer/Judge Prompt 及指标；LoCoMo 自定义 Judge 是项目自选协议，应注明来源与变更，不冒充官方。MemBench 选择题默认 EM（核对官方解析规则）；BEAM rubric 与其他二元判分保持各自语义。查证每个 Benchmark 的实际 Prompt（HaluMem 当前 Answer 继承默认）、题型和 gold 结构；记录版本、路径、差异、局限。不能核实的标为未验证。不能单纯因为重构而悄悄改判分。

融合能力保留六类：事实回忆、多证据综合、时间与顺序、记忆更新、拒答、个性化；先核对现有映射，不要求重新定义理论。每题一个主要能力；无法映射的题不进入融合集合，但仍可进入独立报告。融合主分及各能力分采用逐题等权 micro average；明确 0..1 的评分转换、BEAM 部分正确等差异。固定 suite 声明五个数据集的 variant、版本/样本集合、映射与主指标。禁止用 F1 替代语义判分后冒充同一协议。

缺失预测、评分异常、UNDECIDABLE 与实际答错区别保存。可沿用现有缺失记零和拒判排除的诊断统计，但必须列出固定预期题数、已执行数、计分覆盖率、缺失和拒判数；未完整/未裁决的结果标为 provisional，不得冒充完整可比的正式融合成绩。不得因失败临时删除题目提升分数。原生指标按上游实际规则展示。

## 3. 执行与并发

Conversation 是并发工作单元，默认 1 worker；同一空间内等待每次 ingest 成功后再继续，retrieve/answer 也按序。`after_session_id` 标识流式提问位置；未知引用应报错，不能偷偷变尾题。HaluMem 保留 Session 与问答交错。静态 Benchmark 支持 run/ingest/query/eval；流式只允许 run 或已有产物离线 answer/eval，不允许先全量写入再补查过去。评测问答不自动写回记忆，除非原始数据包含对应消息且协议明确要求。

一个 Conversation 失败应记录并保留其他结果；正式结果不得掩盖失败。有限线程池，不增加嵌套并发或任务平台。区分客户端请求耗时、服务端自报耗时、LLM usage；不同并发配置下性能可比性需说明。

## 4. 实验复用与工程方案

同一真实 Memory Server 方法及声明版本/配置，统一全局模型和五个 Benchmark profile（各自 Prompt/输出预算/指标），以固定 suite 和非密钥有效配置快照判断兼容性。保存共享协议指纹及各 Benchmark 具体配置/数据版本、题目 ID/内容与执行范围。不能只比较 model name 或 run_id；离线重评分也必须记录实际 Judge 配置，不能沿用预测阶段的旧声明。黑盒版本由用户声明，无法独立验证。运行时间、路径、密钥、worker 数等非语义字段不作为主评分协议指纹；影响性能比较的参数另记。

复用逐题结果而不是单 Benchmark 平均值；组合键至少 benchmark+variant+question_id，验证无重复、无缺失、无 smoke/mock/subset 冒充 full、同一协议。完整独立评测可作为融合输入；融合筛选执行可能无法反向恢复原生完整报告。允许用户显式选择 run 目录，不自动扫描所有历史猜测兼容。若没有可验证的旧配置或逐题产物，明确拒绝作为正式融合输入，不发明历史迁移框架。

尽早保存已完成 Conversation 的结果（JSONL 单写入方或原子分片后二次合并均可）；对外最终产物顺序稳定。中断后已落盘结果可供分析/离线答题与评分，不承诺自动续跑或外部 Memory Server 状态恢复；静态 query 复用前核验 ingest run 的完成状态和数据身份。无需数据库。

CLI 建议保留 `run/ingest/query/eval`，增加简单 `aggregate`，支持 `run -b all` 与 `--smoke`；可提供离线 answer 入口以复用保存的 formatted_memory。参数名由实现者核对现有接口，避免无用别名。配置建议 global YAML + 每 benchmark profile + suite YAML，密钥来自环境；不强制大规模搬目录。模块职责以数据适配、协议、模型答题、逐题评分、编排、统计、存储、配置、CLI 为边界；普通函数足够，不创建无必要的 Manager。

## 5. 测试

固定极小、人工构造且符合原始数据格式的五种 fixture，复用正式 Adapter 与流水线，不绕过真实执行路径。建议 12 道题（LoCoMo 2、LongMemEval 5、BEAM 2、MemBench 1、HaluMem 2），可因实际分支调整并报告预计调用数；每 Session 仅一至数条短消息。LoCoMo 至少两隔离空间且一空间有两个 Session；覆盖具名 speaker、时序、拒答路由、选择题、rubric、流式插问。真实冒烟与正式实验使用独立 run ID，不准混入正式统计。冒烟不看答案正确率；合法空记忆、WRONG 或可解析 UNDECIDABLE 仍通过（后者提示）；协议/调用/解析/持久化失败不通过。默认测试使用 mock LLM 和本地 HTTP，无外部 API；真实 smoke 仅显式执行，不自动全量跑。

并发测试使用少量 Conversation（建议 3 个、每个 2 Session、1 问题）、worker=2/3，利用同步原语和计数器断言实际重叠、并发上限、同空间请求顺序、跨空间内容隔离、失败隔离和结果完整；不靠 sleep 总耗时猜测并发。真实 `--smoke -w N` 复用同一 fixture，只验证外部服务可响应。无需压力测试或复杂 benchmark 性能平台。
