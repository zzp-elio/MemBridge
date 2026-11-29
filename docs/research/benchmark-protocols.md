# 五大 Benchmark 上游评测协议核查记录

> 核查日期：2026-11-28 | 依据：本地 `third_party/benchmarks/` 上游源码与 `data/` 实际数据集；LoCoMo 补充对照 `third_party/methods/`。

本文件记录五个 Benchmark 的官方范围、数据 variant、时间字段、Answer/Judge Prompt、评分指标，以及 MemBridge 当前实现的已知差异与未验证范围。

---

## 1. LoCoMo

- **参考源码**：`third_party/benchmarks/locomo-main/`（无 `.git` 元数据，静态快照）；`locomo.prompts` 实际衍生自 `third_party/methods/mem0-main/evaluation/`（`src/openai/predict.py`、`prompts.py`、`metrics/llm_judge.py`）及 `third_party/methods/LightMem/experiments/locomo/`。
- **数据集**：`data/locomo/locomo10.json`（10 个 Conversation，原始共 1,986 道 QA）。
- **原生题型与数量**（实测统计）：
  - `1` (multi-hop): 282 题 -> 融合映射 `multi_hop`
  - `2` (temporal): 321 题 -> 融合映射 `temporal`
  - `3` (open-domain): 96 题 -> 融合映射 `None`（**独立评测必须保留**）
  - `4` (single-hop): 841 题 -> 融合映射 `fact_recall`
  - `5` (adversarial): 446 题 -> 融合映射 `None`
- **时间与说话人**：
  - `session_<n>_date_time` 为字符串，写入 `session_time`；单轮 `turn` 无独立时间戳（`turn_time=None`）。
  - 保留原始人名（如 `Caroline`、`Melanie`）；`blip_caption` 内联为 `(image description: ...)` 文本。
- **官方协议 vs MemBridge 协议差异**：
  1. **Category 5 (Adversarial) 范围**：`locomo10.json` 中 category 5 没有 `answer` 字段，仅含 `adversarial_answer`（错误干扰答案）；官方 `task_eval/gpt_utils.py`（`QA_PROMPT_CAT_5`）将其转为 `(a) Not mentioned in the conversation / (b) {adversarial_answer}` 二选一，而 Mem0 / LightMem / MemOS 等社区评测均排除 category 5，仅测 categories 1–4（共 **1,540** 题）。MemBridge 在 `LoCoMoAdapter` 中显式排除 category 5（记录于 `excluded_question_categories: [5]`），不冒充涵盖 1,986 题。
  2. **Answer & Judge Prompt**：官方 `locomo-main/task_eval/gpt_utils.py` 使用 `QA_PROMPT`（短语作答）及 `evaluation.py` 中的 **PorterStemmer Token F1**（cat 1 按逗号拆分子答案求最大匹配均值，cat 3 按 `;` 取第一段）。MemBridge 默认 profile 沿用 Mem0/LightMem 社区广泛使用的长记忆问答系统 Prompt 与慷慨语义 `LLMJudge`（`verdict: CORRECT | WRONG`，并增加 `UNDECIDABLE` 边界），同时支持零成本 `F1Evaluator`（无词干提取的标准词袋 F1）。因此 LoCoMo Judge 属于**项目显式选择的社区对齐协议**，而非 `locomo-main` 原始代码自带 Judge。

---

## 2. LongMemEval

- **参考源码**：`third_party/benchmarks/LongMemEval-main/`（无 `.git` 元数据，静态快照）：
  - `src/generation/run_generation.py`（第 57 行 `answer_prompt_template`）
  - `src/evaluation/evaluate_qa.py`（第 24–43 行 `get_anscheck_prompt`）
  - `src/evaluation/print_qa_metrics.py`（第 17–33 行统计口径）
- **数据集与 Variant**：
  - `s_cleaned`：`data/longmemeval/longmemeval_s_cleaned.json`（500 题，1 题对应 1 个独立 haystack Conversation）
  - `m_cleaned`：`data/longmemeval/longmemeval_m_cleaned.json`
- **原生题型与数量**（`s_cleaned` 实测统计）：
  - `single-session-user` (70) -> `fact_recall`
  - `single-session-assistant` (56) -> `fact_recall`
  - `multi-session` (133) -> `multi_hop`
  - `temporal-reasoning` (133) -> `temporal`
  - `knowledge-update` (78) -> `memory_update`
  - `single-session-preference` (30) -> `preference`
  - 其中包含 30 道 `question_id` 以 `_abs` 结尾的拒答题 -> 融合映射与裁判路由为 `abstention`。
- **时间字段**：`haystack_dates` 写入 `session_time`，`question_date` 写入 `question_time`。
- **官方协议 vs MemBridge 协议差异**：
  1. **Answer Prompt**：上游 `run_generation.py` 使用 `"I will give you several history chats between you and a user. Please answer the question based on the relevant chat history.\n\n\nHistory Chats:\n\n{}\n\nCurrent Date: {}\nQuestion: {}\nAnswer:"`；MemBridge `configs/benchmarks/longmemeval.yaml` 对齐该模板（`{memory_context}`、`{question_time}`、`{question}`）。
  2. **Judge Prompt**：完全保留 `evaluate_qa.py` 按 `question_type`（及 `_abs` 拒答）分发的五套语义判分规则（包括 `temporal-reasoning` 允许天数误差 ±1、`knowledge-update` 允许包含旧信息但必须给出更新值、`single-session-preference` 不要求覆盖全部 rubric 点、`_abs` 检验是否正确拒答），输出格式从上游自由 `yes/no` 约束为 JSON `{"reason": ..., "verdict": "CORRECT" | "WRONG" | "UNDECIDABLE"}`。
  3. **统计口径**：上游 `print_qa_metrics.py` 同时输出 Overall Accuracy（全题微平均）、Task-averaged Accuracy（6 类宏观均值）与 Abstention Accuracy（`_abs` 准确率）。

---

## 3. BEAM

- **参考源码**：`third_party/benchmarks/BEAM/`（git commit `3e12035532eb85768f1a7cd779832b650c4b2ef9`）：
  - `src/prompts.py`（第 11547–11617 行 `unified_llm_judge_base_prompt`，第 11683–11701 行 `answer_generation_for_rag`）
  - `src/evaluation/run_evaluation.py`、`src/evaluation/compute_metrics.py`
  - `src/answer_probing_questions/long_term_memory_methods.py`
- **数据集与 Variant**：
  - `100k`：`data/BEAM/beam_dataset/100K`（20 个 Conversation，共 400 题，10 类能力各 40 题）
  - `500k`：`data/BEAM/beam_dataset/500K`
  - `1m`：`data/BEAM/beam_dataset/1M`
  - `10m`：`data/BEAM/beam_10M_dataset/10M`（按 `plan-<n>` 批次展开）
- **原生题型与映射**（`100K` 实测统计，共 400 题）：
  - 7 类进入融合：`information_extraction` (`fact_recall`), `multi_session_reasoning` (`multi_hop`), `temporal_reasoning` (`temporal`), `event_ordering` (`temporal`), `knowledge_update` (`memory_update`), `preference_following` (`preference`), `abstention` (`abstention`)，共 280 题。
  - 3 类仅进原生报告（映射为 `None`）：`contradiction_resolution` (40), `instruction_following` (40), `summarization` (40)，共 120 题。
- **时间与文本清理**：`time_anchor` 写入 `turn_time`（会话首个有效 `time_anchor` 作 `session_time`）；裁剪 `content` 末尾的 `->-> a,b` 标记。
- **官方协议 vs MemBridge 协议差异**：
  1. **Answer Prompt**：`configs/benchmarks/beam.yaml` 对齐 `BEAM/src/prompts.py::answer_generation_for_rag`（仅依据给定 context 作答、直接输出答案无多余解释）。
  2. **逐条 Rubric LLM 裁决（已恢复）**：对齐 `compute_metrics.py`，对每道题 `rubric: list[str]` 的**每条标准**独立调用 `unified_llm_judge_base_prompt`（注入 `{rubric_item}` 与 `{predicted_answer}`）输出 `{score: 1.0 | 0.5 | 0.0, reason}`（兼容 JSON `verdict` 与原生数值 `score`），并按 `sum(scores) / len(rubric)` 计算单题均值 `llm_judge_score` 存入 `answer_scores.llm_judge.jsonl`（同时保留逐条 `rubric_results`；任一条出现 `JUDGE_ERROR` 或 `UNDECIDABLE` 时整题升级为对应非正常状态，不取局部平均）。在融合报告中，BEAM 依然保持**整题等权（每题 1 票）**进入 6 类题池，不按 rubric 条数放缩权重。
  3. **`event_ordering` 额外指标（独立记录）**：对齐 `compute_metrics.py::evaluate_event_ordering` / `event_ordering_score(..., align_type="llm")`，先按行切分回答文本并与参考有序事件列表做 LLM 等价对齐（`llm_equivalence` YES/NO，不使用 JSON mode 约束），计算 `precision`、`recall`、`f1`、Kendall $\tau_{\text{norm}} = (\tau_b + 1)/2$ 与 `final_score = tau_norm * f1`，存入逐题 `details["event_ordering_metrics"]` 并在 `summary.llm_judge.json` / `native_report.llm_judge.json` 单独汇总。注：上游 `report_results.py` 表格对 `event_ordering` 列展示 `tau_norm`、其余 9 类展示 `llm_judge_score`；MemBridge 保留 `llm_judge_score` 统一进入 `overall_score`（保障 10 项原生能力同尺度可比且与融合尺度一致），并将 `event_ordering_metrics` 并列展示。
  4. **微调核实备注**：上游 `compute_metrics.py` 传入 `<rubric_item>` 与 `<llm_response>` 时未替换 `<question>`，且除 `event_ordering` 外对其余 9 类误用了 `int(response['score'])`（可能截断 `0.5`）；MemBridge 对全部 10 类统一支持 `{1.0, 0.5, 0.0}` 浮点数及 `UNDECIDABLE`/`JUDGE_ERROR` 边界保护。

---

## 4. MemBench

- **参考源码**：`third_party/benchmarks/Membench-main/`（无 `.git` 元数据，静态快照）：
  - `benchmark/MembenchAgent.py`（第 9–31 行 `INSTRUCTION_THIRD` / `INSTRUCTION_FIRST`，第 93–114 行选项 JSON Schema）
  - `benchmark/env/Membenenv.py`（第 70–81 行严格字母匹配）
  - `benchmark/load_test_data.py`
- **数据集与 Variant**：
  - `0_10k`：`data/membench/Membenchdata/data2test/0-10k/*.json`（4 个文件，3,400 条轨迹/题）
  - `100k`：`data/membench/Membenchdata/data2test/100k/*.json`
- **原生题型与数量**（`0_10k` 实测统计，共 3,400 题）：
  - 进入融合（1,600 题）：`simple` (350) & `lowlevel_rec` (150) -> `fact_recall`；`conditional` (350)、`comparative` (250)、`aggregative` (250)、`RecMultiSession` (50) -> `multi_hop`；`knowledge_update` (200) -> `memory_update`。
  - **独立评测保留全部 11 类原生题型**（不再在加载阶段过滤 `highlevel` 800 / `highlevel_rec` 300 / `noisy` 350 / `post_processing` 350，合计 1,800 题）。
- **说话人与时间**：`FirstAgent` 的 `user`/`agent` 规范为 `user`/`assistant`；`ThirdAgent` 字符串观测记为 `speaker="user"`；正文内嵌 `time: 'YYYY-MM-DD HH:MM'` 提取至 `turn_time`；`QA.time` 写入 `question_time`。
- **官方协议与指标**：
  - Answer Prompt 与 `INSTRUCTION_FIRST` 对齐，要求仅输出选项字母 `A`/`B`/`C`/`D`（默认 `answer.max_tokens: 1024`，保留工作树调大后的容错预算防止推理模型截断）。
  - 主指标为 `ExactMatchEvaluator`（`exact_match`），比对抽取的单字母选项与 `ground_truth`（`A/B/C/D`）。

---

## 5. HaluMem

- **参考源码**：`third_party/benchmarks/HaluMem-main/`（无 `.git` 元数据，静态快照）：
  - `eval/evaluation.py`（第 33–199 行 `process_user` 流式时序，第 333–362 行 `question_answering` 指标）
  - `eval/prompts.py`（第 218–283 行 `EVALUATION_PROMPT_FOR_QUESTION`）
  - `eval/eval_memos.py`（第 172–250 行流式会话写入与即席提问顺序）
- **数据集与 Variant**：
  - `medium`：`data/halumem/HaluMem-Medium.jsonl`（20 用户，1,387 个 Session，3,467 题）
  - `long`：`data/halumem/HaluMem-Long.jsonl`（20 用户，2,417 个 Session，其中 1,030 个为 `is_generated_qa_session=True` 对话，3,467 题）
- **原生题型与数量**（`Medium` / `Long` 实测均为 3,467 题）：
  - `Basic Fact Recall` (746) -> `fact_recall`
  - `Multi-hop Inference` (198) -> `multi_hop`
  - `Dynamic Update` (180) -> `memory_update`
  - `Memory Boundary` (828) -> `abstention`
  - `Memory Conflict` (769) -> `None`（独立评测保留）
  - `Generalization & Application` (746) -> `None`（独立评测保留）
- **任务范围声明（重要）**：
  - HaluMem 官方包含 4 个子任务：Memory Integrity、Memory Accuracy、Memory Update、Question Answering。
  - **MemBridge 当前仅覆盖 Question Answering（QA）任务**（因 MemBridge 将 Memory Server 视为黑盒，不读取服务端内部提取的中间记忆条目列表），不宣称已复现前三项记忆提取子任务。
- **流式时序与私有证据**：
  - 每个 Session 写入后立即执行挂载在该 Session 的 `questions`（`after_session_id = session_id`），`is_generated_qa_session=True` 的对话同样写入记忆（与 `eval_memos.py` 一致）。禁止先全量写入再补查历史问题。
  - 官方 `EVALUATION_PROMPT_FOR_QUESTION` 依赖 `question`、`reference_answer`、`key_memory_points`（来自 `evidence[*].memory_content`）和 `response`，输出三分类 `Correct` / `Hallucination` / `Omission`（得分仅 `Correct` 计 1.0，其余 0.0）。MemBridge 在 `HaluMemAdapter` 中将 `key_memory_points` 写入私有 `GoldAnswerInfo.metadata`，并在 `configs/benchmarks/halumem.yaml` 的 `judge_user` 中注入 `{key_memory_points}`；当前 `LLMJudgeEvaluator` 使用二元 `CORRECT`/`WRONG`/`UNDECIDABLE` 契约，未单独拆分 `Hallucination` 与 `Omission` 二级错误统计（保留为已知局限）。

---

## 未验证事项

1. 以上 5 套 Benchmark 均未在真实付费 LLM API 上跑全量评测；真实模型仅运行过 12 题 `--smoke` 连通性验证，全量流程仅验证了源码核对、本地真实数据加载统计与离线模拟流水线。
2. `BEAM 500K`/`1M`/`10M` 与 `LongMemEval m_cleaned`、`MemBench 100k` 的全量逐题统计分布未逐一扫描，但已确认路径与 adapter 分支存在。

## 上游开源许可核查记录

基于仓库 `third_party/benchmarks/` 上游快照核查结果：

| 上游仓库 | 快照依据 | 许可状态 |
|---|---|---|
| `locomo-main` | `third_party/benchmarks/locomo-main/LICENSE.txt` | **CC BY-NC 4.0**（非商业使用；部分原始资源条款仍适用上游说明） |
| `LongMemEval-main` | `third_party/benchmarks/LongMemEval-main/LICENSE` | **MIT** |
| `BEAM` | `third_party/benchmarks/BEAM/LICENSE` | **MIT** |
| `Membench-main` | `third_party/benchmarks/Membench-main/README.md` | README 徽章标注 **MIT**，仓库内无独立 `LICENSE` 文件；数据集再分发条款未独立核实 |
| `HaluMem-main` | `third_party/benchmarks/HaluMem-main/README.md` | **CC-BY-NC-ND 4.0**（非商业、禁止衍生） |
