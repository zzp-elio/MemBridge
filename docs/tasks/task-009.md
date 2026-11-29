---
id: task-009
title: 开源交付体检、终端实时进度与 README 优化
status: done
depends_on: [task-008]
created: 2026-11-29
---

开始前先读 AGENTS.md 和 STATE.md。

## 为什么做

主要功能已完成，真实 Mem0 五基准 12 题冒烟已通过。本卡是用户明确授权的最后一轮开源交付优化：减少历史冗余，提高可维护性与终端可观测性，让首次访问 GitHub 的用户快速理解、运行和接入 MemBridge。不是继续扩展业务功能，也不是追求无止境的架构完美。

## 参考的 OSS 实现

- 现有 `utils/run_logger.py`（Rich、run.log、events.jsonl）、Prediction/Evaluation Runner、HTTP Provider、CLI、Mem0 Wrapper 与离线测试。
- 复用现有 Rich Progress（必要时 Live）；官方参考 https://rich.readthedocs.io/en/stable/progress.html 。不新增第三方日志或 UI 依赖。
- [架构文档](../architecture.md)、[测试说明](../testing.md)、[决定 003](../decisions/003-mem0-and-ingest-replay.md)、[真实冒烟记录](../research/mem0-integration.md)；以当前源码和已验证结果为准。

## 如何做（技术实现）

### A. 全仓库体检与有依据的清理

1. 检查 Git 跟踪文件、实际调用关系、导入/导出、入口、测试、依赖与文档链接。先列出候选及证据，再做局部清理；仅删除能确认无实际用途的代码。重点核查：
   - `utils/logger.py::get_logger` 与 `storage/artifacts.py` 的两个转换函数：远端初审只找到定义与导出，须在本地核实全部引用（含测试、动态调用、公开用法）再删，同步 __init__ 导出。不要误删真正使用的 RunLogger。
   - 旧命令别名 `memory-benchmark`、旧命名、过时兼容分支、无用 imports/dependencies；确认不影响当前公开用法后仅保留必要入口。不要为了改名而大规模重命名内部 Python 包。
   - `pyproject.toml` 版本 0.2.0 与包 __version__ 0.1.0 不一致，统一版本来源，不擅自发布或打 tag。
   - `scripts/prepare_hf_dataset_bundle.py` 中旧 AgentMemoryBench 名称、旧 Phase 1 范围：判断是否仍用于维护数据仓库；若保留则更新说明，否则有依据地移除。不得改动实际数据或上传 HF。
   - `assets/architecture*.png` 暂无现有 README 引用，核对内容与引用，过时则清理或待新图替换。保留确有用途的 ImageRef、Rich、原生 Adapter 与数据格式所需的 fixture 文件。
2. 检查安装与运行说明、配置模板、CI、Git 忽略规则、Docker 构建上下文。为 Mem0 构建目录增加适当 .dockerignore（防止 .env、运行数据、SQLite、虚拟环境、缓存进入构建上下文），确保源码与依赖文件仍可构建。检查仓库中已跟踪的敏感信息、日志/产物泄露风险；只报告需用户处理的历史凭据或外部问题，不擅自重写 Git 历史。核对干净 checkout 的 uv 安装、CLI help、配置加载与固定 smoke；如果 wheel 安装方式未被承诺或不支持，明确运行方式即可，不建设新的分发体系。检查上游数据来源、引用及再分发许可，无法验证的单独列明，不自行假定获得许可。
3. 核实 task-008 中 LoCoMo 时间描述：原始 `smoke_locomo_b` 有 session_1_date_time（2023-06-03），当前 Adapter、HTTP 序列化与 Wrapper 均有传递/拼入时间路径。使用现存脱敏产物及本地离线请求捕获证明实际传输，修正“未提供 session_time”的不准确或未经验证归因。若时间确实正常传输，保留 Mem0 时间理解限制，不改其 Prompt、提取或检索算法；如发现真实传输缺陷，提供证据并仅做必要修复。不能把离线复现冒充已保存的真实请求。

### B. 终端实时实验进度（用户明确要求，核心交付）

运行实验时用户必须能实时看到做到哪一步，而非等结束才打印结果。优先复用 RunLogger 与 Rich Progress，简单、清晰、不刷屏。

- 启动时显示 benchmark/variant、run ID、数据规模（Conversation/Session/Question）、并发数、实际模型配置（只显示非敏感字段）。`run -b all` 展示五基准整体进度及当前基准，明确等待、运行、成功、失败/中断；单基准显示当前执行状态。
- 按实际执行路径展示 Ingest（已确认成功的 Session 数/总数）、Retrieve & Answer（实际完成的 Question 数/总数）、Evaluation（实际处理的题数及 metric；多指标按指标区分，不把 rubric/对齐调用冒充题数），显示已运行时间、实际活跃 Conversation worker 数及失败数。区分成功与已处理失败项，失败不虚假补齐到 100%；终止时允许显示未执行剩余工作。去重返回的 Session 仍计为客户端已确认完成，不能将其伪装为新的记忆写入。HaluMem 保持严格交错，不为展示改成全局三阶段执行。
- `ingest`、`ingest --resume`、`query`、离线 `answer`、`eval` 仅显示适用阶段；总数来自实际选定数据/产物。aggregate、print-config、help 无需动态面板。不得通过日志再查询远端或重复调用模型。
- 进度与普通运行诊断使用 stderr（避免 Rich Live 重定向 stdout、污染最终 JSON）；TTY 动态刷新并在结束/异常/Ctrl+C 时可靠退出；非 TTY、重定向、CI 降级为少量普通文本进度，不输出 ANSI 控制序列。既有退出码、并发和故障隔离不变。
- 保留每个实验的 `logs/run.log`（可读文本）及 `logs/events.jsonl`（结构化事件），按需完善 RunLogger，统一 INFO/WARNING/ERROR/DEBUG 级别；记录启动、阶段和 Conversation 生命周期、Session 成功/失败、重试、检索/答题/评分进度及最终摘要。详细事件可以落盘，终端只保留有用进度与异常；不为每条细粒度事件刷新整个界面。修复当前 Conversation 失败重复记录，Evaluation Runner 不再用 stdout print 输出进度。HTTP 重试记录端点类别、尝试次数与安全错误摘要，不改变重试策略。幂等跳过可在能可靠观察到服务端响应时标记；不要把所有服务端都假设为 Mem0。
- 使用现有锁或最小线程安全计数/回调，在实际成功/失败边界更新，不新增事件总线、后台任务调度、全局状态机或独立 UI 框架。日志不默认记录完整对话、Prompt、记忆、答案、请求/响应 body、认证头、密钥或带凭据的 URL；异常信息需脱敏，Rich markup 安全处理。真实 API 内容仍只在既有产物中按现有边界保存。
- 离线验证：用现有 loopback HTTP 与 Fake LLM，证明长时间运行中进度会更新，而不是只在完成时绘制；验证 w=1/w=2、静态/流式、阶段模式、重试与故障、中断收尾、非 TTY、最终 stdout JSON 可解析、日志无密钥/重复失败事件。优先扩充现有测试，避免庞大测试基础设施。抓取一张实际运行的脱敏终端截图或真实终端录制帧，明确标注为离线 smoke（若使用 Fake）；不能伪造 Mem0 实测截图，也不重新发起付费测试。

### C. README 与开源展示

- 中英文 README 同步整理：项目价值/核心特性、架构图、五基准和六类能力、Quick Start（先跑起来）、Mem0 Docker 真实参考接入、常用命令、报告示例、详细文档、许可/致谢。保留准确的 9307 原生题/5776 融合题与 12 题 smoke 边界，不能把 79.17% 诊断分当作正式准确率。
- README 目前约 460 行，详细 HTTP 字段、全部 CLI 参数、完整产物结构与边界可以迁至现有技术指南或小型独立参考页；保证信息不丢、链接有效、使用示例可复制。优先易读，不机械追求固定行数。补齐真实 CI/Python/License 等必要徽章（不用虚构覆盖率或排名）。
- 视觉方向：干净的专业开源项目风格；整体架构图展示 Adapter/Runner、黑盒 Memory Server、Answer/Judge 与报告，第二张可展示 Conversation 并发/Session 串行及 HaluMem 交错，第三张为真实终端进度截图。使用可维护的 SVG/Mermaid 或现有正确资源，不用生成假的实验结果。Gemini 完成文档结构、实际截图与初步图文整理；最终视觉设计/架构图由 ChatGPT 独立审查和完善。无需等待视觉审查才开展其余工作。
- 清理公开文档中仅对内部开发者有意义的授权/任务历史措辞。STATE 更新至最终状态，历史任务卡和决定保留；修正当前状态与实际事实不一致的描述，不抹掉有用历史证据。维护 docs/guide 与 architecture/testing 说明；不更新外部 HF 页面或仓库设置，除非用户另行要求。

## 要创建或修改的文件

- `src/memory_benchmark/utils/`、CLI、Prediction/Evaluation Runner、HTTP Provider 等实际需要日志接入的模块及对应测试；仅在核实后清理冗余文件。
- `pyproject.toml`、包版本、`uv.lock`（仅有必要时）、`scripts/`、忽略配置、Mem0 Docker 构建上下文及必要 CI 检查。
- `README.md`、`README_zh.md`、`assets/`、`docs/guide/`、`docs/architecture.md`、`docs/testing.md`、`docs/research/mem0-integration.md`、STATE、本卡；如有必要新建简洁 CLI/协议参考页。
- 提交清理清单：每项删除/修改的原因、调用关系或证据、验证方式；保留项/未验证项和真实测试结果。

## 验收标准

- [x] 已检查全仓库结构、代码引用、依赖、配置、安装、Docker、CI、数据出处/许可与敏感信息；清理有证据，不改变已确认业务语义。
- [x] 终端运行中实时显示真实进度、耗时、实际 worker 和故障，单/五基准及适用阶段均正常；非 TTY 降级，stdout JSON 不被污染，异常/中断正常收尾。
- [x] run.log 与 events.jsonl 实际记录关键事件，重试可定位，无重复失败事件和明文密钥；离线测试覆盖关键行为，已有 5 基准 12 题 smoke 与静态恢复回归通过。
- [x] 中英文 README 面向外部用户、图文清晰、常用命令可复制、详细参考可达、无虚构成绩；提供实际脱敏终端截图并标注运行类型；修正 LoCoMo 时间归因和过时 STATE 表述。
- [x] 干净环境安装及 CLI 入口检查、`uv sync --group dev`、`uv lock --check`、`uv run pytest -v`、独立 Mem0 FastAPI 契约测试、`uv run python scripts/check_tasks.py`、`git diff --check` 通过；Docker 上下文改动后验证无付费 API 的构建/就绪（若环境阻塞如实记录）。汇报实际结果、跳过项、修改清单与限制。

## 不要做的事

不重写架构、不改变五基准评测协议、官方 Prompt、评分/融合口径、HTTP 契约、并发、隔离与恢复语义；不引入新记忆系统、日志平台、事件总线、数据库、Web UI、复杂进度框架或大规模格式化重写。不要为了消除静态分析告警而改动无关代码。不执行新的付费 API、全量评测，不修改真实数据、已有实验产物、用户本地 .env 或无关工作树；不提交敏感信息、虚假截图；不擅自 push、打 tag、发布 Release 或上传数据。

## 备注

- 2026-11-29：用户已明确授权本卡全部实施，可直接认领，无需逐项等待批准。日志实时进度是本卡必要功能，而非可选美化。基线提交 `5c23356`；独立审查确认 CI 70 passed / 1 skipped（本地完整数据缺失），真实 smoke 结果来自 task-008 本地实测记录。
- 2026-11-29 收尾与验收记录：
  1. **清理与重构清单**：
     - 零引用删除：`src/memory_benchmark/utils/logger.py`（`get_logger`/`setup_root_logger`）及 `utils/__init__.py` 导出；`src/memory_benchmark/storage/artifacts.py`（`dataset_to_public_question_records`/`dataset_to_private_label_records`）及 `storage/__init__.py` 导出；`core/entities.py::EvaluationResult`；`core/exceptions.py::{UnknownBenchmarkError,AdapterAlreadyRegisteredError}`；`core/__init__.py` 未使用重导出 `deep_merge`（补 `BenchmarkProfile`）；`benchmark_adapters/base.py::sorted_json_files`；`benchmark_adapters/locomo.py::_evidence_to_list`；`benchmark_adapters/longmemeval.py::LONGMEMEVAL_SOURCE_PATH`；`readers/answer.py::_format_options_text`；`evaluators/__init__.py::list_metrics`；`runners/prediction.py::PredictionRunSummary.failed_count`；`runners/evaluation.py::{_excluded_from_mean,_is_judge_error,_needs_human_review,_mean_score}`；清理过时 JPEG 资源 `assets/architecture.png` 与 `assets/architecture_en.png`；清理测试未用导入（`test_mem0_integration_wrapper.py`、`test_provider_protocol.py`）。
     - 入口与版本唯一来源：移除旧脚本别名 `memory-benchmark`（`pyproject.toml` 保留 `membridge`），`src/memory_benchmark/__init__.py` 通过 `importlib.metadata.version("membridge")` + `pyproject.toml` 回退统一为 `0.2.0`（含 `tests/test_config.py::test_package_version_matches_pyproject`）；修正 `__main__.py` 过时 docstring。
     - 工具与构建上下文：更新 `scripts/prepare_hf_dataset_bundle.py` 的仓库链接、基准范围及上游许可声明（未上传 HF，未改动本地真实数据集）；新增 `integrations/mem0/.dockerignore`，验证 `docker compose -f integrations/mem0/docker-compose.yml config --quiet` 与无密钥上下文 Docker 构建就绪（`transferring context: 93B`、`mem0ai==2.0.4`）。
     - LoCoMo 时间归因核查：`fixtures/smoke/data/locomo/locomo10.json` 中 `smoke_locomo_b` 存在 `session_1_date_time: "10:00 am on 3 June, 2023"`，由 `test_mem0_integration_wrapper.py::test_locomo_smoke_session_time_reaches_http_payload_and_mem0_messages` 离线实测证实 HTTP 与 Wrapper 均正确传递；区分“真实冒烟未落盘 `/ingest` 原始请求体”与“离线请求核查结论”，同步更正 `docs/research/mem0-integration.md`。
     - 保留与许可核查：`ImageRef`、Rich 依赖、全部 5 个 Adapter、10 个随包 smoke fixtures 均验证在用；`third_party/benchmarks/` 核查 LoCoMo (`CC BY-NC 4.0`)、LongMemEval (`MIT`)、BEAM (`MIT`)、MemBench（代码徽章 `MIT`，数据集再分发条款未独立核实）、HaluMem (`CC-BY-NC-ND 4.0`)；跟踪与 Git 历史扫描无 `.env`/`*.db`/`outputs/` 或硬编码凭据泄露。
  2. **终端进度、日志与视觉展示**：
     - 完善 `utils/run_logger.py`、`core/provider_protocol.py`、`evaluators/llm_judge.py`、`runners/{prediction,evaluation}.py`、`__main__.py` 及新增 `tests/test_progress_and_logging.py`：`stderr` Rich TTY 动态进度条 + 非 TTY 纯文本节流降级、`stdout` 纯 JSON 隔离、修复 `conversation_failed` 重复写入、去除 `evaluation.py` `stdout` `print()`、记录 HTTP/Judge 重试与脱敏边界。
     - 制作并视觉预览 `assets/architecture.svg`、`assets/execution-concurrency.svg`，并由本地 echo HTTP + Stub OpenAI 真实跑通 `membridge run -b all --smoke -w 2` 截取脱敏 SVG 终端图 [`assets/terminal-progress-smoke.svg`](../../assets/terminal-progress-smoke.svg)（明确标注离线 mock `0.0000` 诊断）。
     - 精简重构中英文 `README.md` / `README_zh.md`，沉淀 [`docs/guide/cli-and-artifacts.md`](../guide/cli-and-artifacts.md)，同步更新 `docs/architecture.md`、`docs/testing.md`、`docs/guide/`、`docs/research/benchmark-protocols.md` 与 `STATE.md`。
  3. **未验证与限制边界**：未调用新的付费 API；未运行全量 9,307 题真实实验；`uv sync --locked` 干净检出验证（`--help`、`__version__ == 0.2.0`、`--print-config`、仓库内外 `--smoke`、`wheel` 内含全部 10 个 smoke fixture）全部离线通过；待用户交由 ChatGPT 最终独立审查并决定提交/发布。
