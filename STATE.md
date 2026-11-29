# MemBridge · STATE.md

> 项目状态唯一来源。卡片 frontmatter 与下表同步。任务完成状态不等同于独立审查通过。

## 当前焦点

- 已完成 `task-001` 至 `task-005` 重构与离线验证，并已完成 **BEAM `event_ordering` 对齐异常处理的最终收口**：保留上游 `"yes" in raw.lower()` 对齐判断口径，同时修复异常在 `EvaluationRunSummary` / `summary.*.json` / `native_report.*.json`（`event_ordering_error_count` 与 `provisional=True`、`formal_eligible=False`）、`reporting/fusion.py` 正式融合准入拦截及 CLI/`--smoke` 非零退出码中的传播。
- 已完成主要功能开发任务 `task-001` 至 `task-008`：包含三项审查小修（`synchronous=FULL`、SQLite 异常回滚与 500 错误响应、`integrations/mem0/README.md` 措辞清理）、经用户授权的 Mem0 + Qdrant 五基准 12 题真实端到端 `--smoke` 验证（`gpt-4o-mini` / `text-embedding-3-small` 1536 维 / `-w 2`，全链路通过且无密钥泄露），以及中英文 README / 测试文档 / 调研记录的开源发布收口。
- 已完成 `task-001` 至 `task-009` 全部既定任务（含最新 [task-009](docs/tasks/task-009.md) 开源交付体检、有依据冗余清理、Rich `stderr` 实时进度与 `run.log`/`events.jsonl` 可观测性完善、中英文 README 及 SVG 图文展示优化），现等待 ChatGPT 最终独立审查。
- 范围边界维持不变：只保留 Mem0 开源版作为唯一真实参考接入，未接入其他记忆系统，未执行全量 9,307 题评测，版本/Tag/推送由用户决定。

## 任务表

- [task-001](docs/tasks/task-001.md) | done | 基线核对、开发规范与协议精简
- [task-002](docs/tasks/task-002.md) | done | 原生数据与评测协议、执行流水线重构
- [task-003](docs/tasks/task-003.md) | done | 实验产物、配置快照与融合评测
- [task-004](docs/tasks/task-004.md) | done | 固定冒烟集合、并发测试与文档收口
- [task-005](docs/tasks/task-005.md) | done | 独立审查返修、BEAM 官方评分与 CLI 文档完善
- [task-006](docs/tasks/task-006.md) | done | Mem0 OSS HTTP Wrapper 与离线契约测试
- [task-007](docs/tasks/task-007.md) | done | Mem0 独立 Docker 部署与接入文档
- [task-008](docs/tasks/task-008.md) | done | 授权真实端到端冒烟与开源发布收口
- [task-009](docs/tasks/task-009.md) | done | 开源交付体检、终端实时进度与 README 优化

## 交付路线（已完成既定阶段，待独立审查）

用户已明确收缩接入范围：MemBridge 的交付目标是一个可使用、可扩展的评测框架，而非覆盖所有记忆系统。只需提供一个真实接入示例并验证完整链路。以下路线 `task-001` 至 `task-009` 已全部完成；技术细节见 [Mem0 调研](docs/research/mem0-integration.md) 与 [决定 003](docs/decisions/003-mem0-and-ingest-replay.md)。

| 顺序 | 工作 | 状态 | 对应卡片 | 完成条件 |
|---|---|---|---|---|
| 1 | 最终小范围返修 | done | - | 保留 BEAM 上游 `yes` 等价判断；修复对齐调用异常在摘要、原生报告、`provisional`、正式融合准入与 CLI/冒烟非零退出码中的传播并补齐离线回归 |
| 2 | Mem0 OSS 参考接入及静态 Ingest 恢复 | done | [task-006](docs/tasks/task-006.md) | 固定 `mem0ai==2.0.4`；完整 Session 一次 add、content 保留 speaker 与时间、SQLite 成功记录幂等、SDK 异常正常传播；显式静态 `ingest --resume` 从头重发，核对原实验身份，离线回归通过 |
| 3 | Mem0 独立 Docker 部署与接入文档 | done | [task-007](docs/tasks/task-007.md) | 基于 `qdrant/qdrant:v1.15.3` 与持久化卷提供可复现 `Dockerfile` + `docker-compose.yml`，默认 `MEM0_TELEMETRY=false`、Build 期预装 `en_core_web_sm`、单进程 `uvicorn --workers 1`；完成无付费 API 镜像构建与就绪检查，撰写 `integrations/mem0/README.md` |
| 4 | 真实端到端冒烟 | done | [task-008](docs/tasks/task-008.md) | 经用户明确授权后启动真实 Mem0 + Qdrant，执行 `uv run membridge run -b all --smoke -w 2`，核验五基准 12 题全链路、HaluMem 交错时序、BEAM 逐 rubric 与事件排序及诊断报告，如实记录配置、调用量、耗时与限制 |
| 5 | 真实冒烟后的文档收口 | done | [task-008](docs/tasks/task-008.md) | 更新公开 README 链接、校验全量离线测试、CI 与文档一致性 |
| 6 | 最终开源交付体检 | done | [task-009](docs/tasks/task-009.md) | 有依据的代码/配置清理、Rich 实时进度及结构化日志、真实脱敏终端截图、中英文 README 和技术文档、干净安装与全量离线回归；独立审查后由用户决定版本发布 |

范围边界：

- 不接入 MemoryOS、LightMem、SimpleMem、A-Mem 等其他系统；不构建统一 SDK、插件管理平台或多系统部署矩阵。
- 不要求跑 9,307 道全量真实题目，也不以比较各记忆系统准确率为交付目标；不自动启动付费调用。
- 不改变已确定的 HTTP 契约、评测协议、并发和融合架构。保留已实现的用户显式静态 ingest --resume；不做流式恢复、客户端 Session 状态表、远端断点查询、自动恢复、跨存储事务、分块或 Monkey Patch。接入方依赖与评测框架依赖保持隔离；不将第三方整个源码或密钥提交到仓库。
- 先用本地 Fake/HTTP 契约测试验证 Wrapper（`task-006`），再验证容器构建与健康启动（`task-007`），最后经授权进行真实测试（`task-008`）；未跑的真实实验不标为完成。

## 当前技术决定

- [001](docs/decisions/001-refactor-contract.md)：本轮业务契约与工程边界；明确区分已确定规则与待查证上游细节。
- [002](docs/decisions/002-evaluation-fidelity-and-reuse.md)：恢复 BEAM 官方评分、明确实验复用与报告边界。

- [003](docs/decisions/003-mem0-and-ingest-replay.md)：最小 Mem0 接入与显式静态 Ingest 重发恢复（已实施）。

## 验证状态

已执行全套离线验证（`uv sync --group dev`、`uv lock --check`、`uv run pytest -v`：77 passed、0 failed、0 skipped，含零引用/版本一致性、Mem0 Wrapper 契约/持久幂等/`synchronous=FULL`/SQLite 失败回滚/LoCoMo `session_time` 透传、Rich/非 TTY 实时进度与日志脱敏/重试/中断清理、静态 `ingest --resume` 及文档链接防漂移校验；隔离环境 FastAPI 入口及 `mem0ai==2.0.4` 接口校验 `integrations/mem0/test_app.py`：1 passed；干净检出 `uv sync --locked` / CLI `--help` / `__version__ == 0.2.0` / `--print-config` / `--smoke` 及仓库外 `--project-root` 执行、`docker compose -f integrations/mem0/docker-compose.yml config --quiet`、`uv run python scripts/check_tasks.py` 与 `git diff --check` 均通过）以及经用户前期授权的历史真实端到端冒烟（`run_id=smoke_mem0_v204_20261129`、`mem0ai==2.0.4` + `qdrant/qdrant:v1.15.3`、`gpt-4o-mini` / `text-embedding-3-small` 1536 维、`-w 2`，5 基准 12 题 100% 完成与评判、产物无密钥泄露）。**尚未执行且不宣称通过**：全量 9,307 题真实实验、其余外部记忆系统对比及跨系统排行榜。

独立审查：前序基线提交 `5c23356` 的 [CI](https://github.com/zzp-elio/MemBridge/actions/runs/46229782388) 为 70 passed、1 skipped（本地完整数据缺失）；task-001 至 task-008 主体已通过审查。task-009 已在本工作树完成并通过全部离线与干净安装验收（未重跑付费真实 API），等待 ChatGPT 最终独立审查，提交、版本发布与远端推送均由用户决定。
