---
id: task-003
title: 实验产物、配置快照与融合评测
status: done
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

- [x] 已完成 Conversation 在后续失败时仍可读；保存结果可离线重答或重评，不调用 Memory Server。
- [x] 不同 benchmark 专属 Prompt 可处于同一共享协议；变更模型、评分规则、声明 memory 版本或数据范围时不错误复用。
- [x] 用人工逐题分数断言 micro average、六类筛选、重复/缺失/拒判处理；不同题量不误用数据集均分。
- [x] 正式聚合拒绝 smoke/mock/subset、未完成或不兼容输入；诊断报告明确覆盖率及 provisional；无需真实 API。

通用检查：`uv run pytest`（按卡选择定向/全量）、`uv run python scripts/check_tasks.py`、`git diff --check`。

## 不要做的事

不建数据库、自动实验发现、自动断点续跑平台；不把所有指标硬合成一个效率总分。

## 备注

- 本卡是用户已讨论方向的实施计划，尚未执行。若本地基线不同，以实际证据调整范围并记录。
- 验收时追加实际命令、结果、未验事项及关键取舍。
- 实际修改与新增文件：
  - `configs/suite.yaml` & `src/memory_benchmark/core/config.py` / `core/__init__.py`（固定 5 基准 6 类融合套件配置、`load_suite_config()`、`semantic_dict()`、`protocol_snapshot()`、`shared_protocol_baseline()`，并在未提供本地 `configs/` 时安全回退打包默认配置但不交叉读取无关 `.env`）；
  - `src/memory_benchmark/storage/atomic.py`、`storage/__init__.py`、`storage/experiment_paths.py`（`file_sha256`、`native_report_path`）；
  - `src/memory_benchmark/runners/prediction.py`（主线程按 Conversation 完成即时增量 append 落盘 + 最终确定性排序重写与 `manifest.json` 状态收口；`compute_question_set_sha256` 与静态 `ingest` -> `query` 一致性核验；`run_offline_answer()` 离线复用 `formatted_memory` 重答）；
  - `src/memory_benchmark/runners/evaluation.py`（落盘 `prediction_file_sha256` 与实际 `evaluation_protocol`，同步回写 `manifest.json["stages"]["eval"]`）；
  - `src/memory_benchmark/reporting/{__init__.py,native.py,fusion.py}`（`build_native_report` 原生报告含 LongMemEval `task_averaged_score` 与 `answer_llm_usage`；`aggregate_suite_runs` 显式 `--runs` 聚合、复合键唯一性、0..1 校验、全题池 micro average 与严格正式准入/诊断报告）；
  - `src/memory_benchmark/__main__.py`（新增 `answer`、`aggregate` 与 `run -b all`，新增 `--server-method`/`--server-version`/`--diagnostic`/`--output`，`--metrics` 默认读取 profile 配置，并在执行 `llm_judge` 前检查密钥）；
  - `tests/test_task003_artifacts_and_reporting.py`。
- 关键取舍：
  1. Conversation 完成时在主线程通过 `JsonlWriter` 增量写 `method_predictions.jsonl` 与 `answer_prompts.prediction.jsonl` 并原子更新 `conversation_status.json`，循环退出（含 `finally`）后按原始索引顺序执行最终原子覆盖写入，既避免中断丢成果，又保持确定性顺序且无需额外分片目录/合并复杂度。
  2. 为防止离线重答后误用重答前的旧评分文件，`manifest.json` 与 `summary.<metric>.json` 同时记录 `prediction_file_sha256`，`aggregate_suite_runs` 据此直接拒绝陈旧评估产物。
  3. 融合主指标以 `configs/suite.yaml` 为唯一真源（LoCoMo/LongMemEval/BEAM/HaluMem 使用 `llm_judge`，MemBench 使用 `exact_match`），跨基准允许合法保留各自的 Prompt、token 预算及 0/0.5/1 vs 0/1 规则，但统一要求相同的 `memory_server` 声明、全局基线与共享 LLM 模型族。
- 验证命令及结果：`uv run pytest -v && uv run python scripts/check_tasks.py && git diff --check` -> `68 passed in 10.96s`，`Task consistency OK: 4 cards`，`git diff --check` 无输出通过（零外部付费 LLM API，全部融合均分与兼容性断言通过离线合成/本地产物验证）。
- 未验证项：使用真实外部 LLM API 在完整 5 基准输出产物上的 `run -b all` 与 `aggregate` 尚未运行（需用户另行授权付费 API 与完整测试）。
