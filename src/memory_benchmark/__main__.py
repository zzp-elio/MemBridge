"""MemBridge 命令行入口 (`membridge` / `python -m memory_benchmark`)。

提供阶段解耦子命令架构：
1. `run`：一站式单基准 (`-b locomo`) 或五基准融合套件 (`-b all`) 全流程评测；
2. `ingest`：阶段一，仅将静态对话历史写入外部 Memory Server；
3. `query`：阶段二，核验已有 ingest 空间后检索并生成回答（流式 Benchmark 禁止使用）；
4. `answer`：离线重答，直接复用已保存的 `formatted_memory` 调用 Answer LLM（不调用 Memory Server）；
5. `eval`：阶段三，仅离线读取预测产物计算评测指标与原生报告；
6. `aggregate`：显式选取多份完整单基准产物，校验协议一致性后输出 6 类融合报告。
"""

from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
import os
import subprocess
import sys
import uuid
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from memory_benchmark.benchmark_adapters import (
    get_adapter,
    list_benchmarks,
    smoke_fixtures_root,
)
from memory_benchmark.core import (
    AppConfig,
    BenchmarkProfile,
    ConfigurationError,
    Conversation,
    Dataset,
    MemoryBenchmarkError,
    MemoryProvider,
    create_provider,
    list_methods,
    load_app_config,
    load_suite_config,
)
from memory_benchmark.evaluators import create_evaluator, list_evaluators
from memory_benchmark.readers import (
    FakeAnswerLLMClient,
    FrameworkAnswerReader,
    OpenAICompatibleAnswerLLMClient,
)
from memory_benchmark.reporting import aggregate_suite_runs, build_native_report
from memory_benchmark.runners.evaluation import run_artifact_evaluation
from memory_benchmark.runners.prediction import (
    PredictionRunPolicy,
    run_offline_answer,
    run_predictions,
)
from memory_benchmark.storage import RunContext
from memory_benchmark.utils.run_logger import (
    ExperimentProgress,
    format_run_banner,
    redact_url,
    sanitize_log_text,
)

_SUBCOMMANDS = {"run", "ingest", "query", "answer", "eval", "aggregate"}


def generate_run_id(benchmark: str, method: str) -> str:
    """生成不会与上一次默认实验撞车的 run_id。"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{benchmark}_{method}_{stamp}_{uuid.uuid4().hex[:8]}"


def _validate_run_id(run_id: str) -> str:
    if (
        not isinstance(run_id, str)
        or not run_id.strip()
        or run_id.strip() in {".", ".."}
        or "/" in run_id
        or "\\" in run_id
    ):
        raise ConfigurationError("run_id must be a single non-empty path segment")
    return run_id.strip()


def _prepare_run_directory(
    output_root: Path,
    run_id: str,
    *,
    allow_existing: bool = False,
) -> None:
    run_dir = output_root / run_id
    occupied = run_dir.exists() and any(run_dir.iterdir())
    if occupied and not allow_existing:
        raise ConfigurationError(
            f"Run directory already exists: {run_dir}. "
            "Choose a new --run-id. Existing experiment files are left unchanged."
        )


def _git_commit(project_root: Path) -> str | None:
    try:
        output = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=project_root,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except (subprocess.CalledProcessError, OSError):
        return None
    commit = output.strip()
    return commit or None


def _slice_dataset(
    dataset: Dataset,
    smoke: bool = False,
    max_conversations: int | None = None,
    max_questions: int | None = None,
    max_sessions: int | None = None,
    max_turns_per_session: int | None = None,
) -> Dataset:
    """数据集裁剪引擎：支持 `--smoke` 快速冒烟或指定维度裁剪。"""
    convs: list[Conversation] = []
    base_convs = list(dataset.conversations)

    if smoke:
        max_conversations = 1
        max_sessions = 1
        max_questions = 1

    if max_conversations and max_conversations > 0:
        base_convs = base_convs[:max_conversations]

    for c in base_convs:
        sessions = list(c.sessions)
        sessions_truncated = False
        if max_sessions and max_sessions > 0 and len(sessions) > max_sessions:
            sessions = sessions[:max_sessions]
            sessions_truncated = True
        if max_turns_per_session and max_turns_per_session > 0:
            sessions = [
                replace(s, turns=list(s.turns[:max_turns_per_session]))
                for s in sessions
            ]
        questions = list(c.questions)
        if sessions_truncated:
            kept_session_ids = {s.session_id for s in sessions}
            questions = [
                q
                for q in questions
                if q.after_session_id is None or q.after_session_id in kept_session_ids
            ]
        if max_questions and max_questions > 0:
            questions = questions[:max_questions]
        q_ids = {q.question_id for q in questions}
        gold_answers = {qid: ga for qid, ga in c.gold_answers.items() if qid in q_ids}
        convs.append(
            replace(
                c,
                sessions=sessions,
                questions=questions,
                gold_answers=gold_answers,
            )
        )
    return Dataset(dataset.dataset_name, convs, dict(dataset.metadata))


def _add_common_data_args(parser: argparse.ArgumentParser, *, allow_all: bool = False) -> None:
    g = parser.add_argument_group("Benchmark & Data Options")
    bench_choices = list_benchmarks() + (["all"] if allow_all else [])
    g.add_argument(
        "-b",
        "--benchmark",
        default="locomo",
        choices=bench_choices,
        help="Target benchmark dataset (use 'all' with 'run' for full 5-benchmark suite).",
    )
    g.add_argument(
        "-V",
        "--variant",
        default=None,
        help="Dataset variant (e.g., s_cleaned, m_cleaned, 100k, 0_10k, medium, long).",
    )
    g.add_argument(
        "--smoke",
        action="store_true",
        default=False,
        help="Run curated 5-benchmark fixed minimal raw-format smoke fixtures without modifying real data.",
    )
    g.add_argument(
        "--project-root",
        default=".",
        help="Path to project root directory.",
    )
    g.add_argument(
        "--print-config",
        action="store_true",
        default=False,
        help="Print effective redacted configuration snapshot and exit.",
    )
    g.add_argument("-c", "--max-conversations", type=int, default=None, help=argparse.SUPPRESS)
    g.add_argument("-q", "--max-questions", "--max-questions-per-conversation", type=int, default=None, dest="max_questions", help=argparse.SUPPRESS)
    g.add_argument("--max-sessions", "--max-sessions-per-conversation", type=int, default=None, dest="max_sessions", help=argparse.SUPPRESS)
    g.add_argument("--max-turns", "--max-turns-per-session", type=int, default=None, dest="max_turns", help=argparse.SUPPRESS)


def _add_common_conn_args(parser: argparse.ArgumentParser) -> None:
    g = parser.add_argument_group("Memory Server Connection Options")
    g.add_argument(
        "-u",
        "--server-url",
        default="http://127.0.0.1:8002",
        help="Base URL of target Memory Server (default: http://127.0.0.1:8002).",
    )
    g.add_argument(
        "--server-method",
        default=None,
        help="Caller-declared Memory Server system name recorded in manifest (query inherits prior ingest declaration if omitted).",
    )
    g.add_argument(
        "--server-version",
        default=None,
        help="Caller-declared Memory Server version/config identifier recorded in manifest (query inherits prior ingest declaration if omitted).",
    )
    g.add_argument(
        "--timeout-seconds",
        type=float,
        default=None,
        help="HTTP read timeout for ingest and retrieve. Default remains 1800 seconds.",
    )
    g.add_argument(
        "-m",
        "--method",
        default="http",
        choices=list_methods(),
        help=argparse.SUPPRESS,
    )


def _add_common_exec_args(parser: argparse.ArgumentParser) -> None:
    g = parser.add_argument_group("Execution & Concurrency Options")
    g.add_argument(
        "-w",
        "--max-workers",
        type=int,
        default=1,
        help="Max worker threads for concurrent conversation evaluation.",
    )
    g.add_argument(
        "--run-id",
        default=None,
        help="Explicit experiment run_id. Defaults to a unique generated id. An existing directory is refused.",
    )


def _add_metrics_and_llm_args(parser: argparse.ArgumentParser, *, include_metrics: bool = True) -> None:
    g = parser.add_argument_group("Metrics & LLM Options" if include_metrics else "LLM Options")
    if include_metrics:
        g.add_argument(
            "--metrics",
            default=None,
            help=f"Comma-separated answer metrics ({', '.join(list_evaluators())}); defaults to benchmark profile metrics.",
        )
    g.add_argument(
        "--mock-llm",
        action="store_true",
        default=False,
        help="Force using offline deterministic FakeAnswerLLMClient instead of real external LLM API.",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="membridge",
        description="Standardized C/S evaluation middleware for AI Agent long-term memory systems.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    _add_common_data_args(parser, allow_all=True)
    _add_common_conn_args(parser)
    _add_common_exec_args(parser)
    _add_metrics_and_llm_args(parser, include_metrics=True)

    subparsers = parser.add_subparsers(dest="subcommand", help="Available subcommands")

    p_run = subparsers.add_parser("run", help="Run end-to-end benchmark evaluation (Ingest -> Query -> Evaluate).")
    _add_common_data_args(p_run, allow_all=True)
    _add_common_conn_args(p_run)
    _add_metrics_and_llm_args(p_run, include_metrics=True)
    _add_common_exec_args(p_run)

    p_ingest = subparsers.add_parser("ingest", help="Stage 1 only: Ingest static dialogue sessions into Memory Server.")
    _add_common_data_args(p_ingest, allow_all=False)
    _add_common_conn_args(p_ingest)
    _add_common_exec_args(p_ingest)
    p_ingest.add_argument(
        "--resume",
        action="store_true",
        default=False,
        help="Explicitly replay all sessions from start for an incomplete static ingest run (requires --run-id and server-side idempotency).",
    )

    p_query = subparsers.add_parser("query", help="Stage 2 only: Retrieve memories and generate answers (static benchmarks only).")
    _add_common_data_args(p_query, allow_all=False)
    _add_common_conn_args(p_query)
    _add_metrics_and_llm_args(p_query, include_metrics=False)
    _add_common_exec_args(p_query)

    p_answer = subparsers.add_parser("answer", help="Offline answer generation using saved formatted_memory without calling Memory Server.")
    p_answer.add_argument("--run-dir", required=True, help="Existing run directory containing answer_prompts.prediction.jsonl.")
    p_answer.add_argument("-b", "--benchmark", default=None, choices=list_benchmarks(), help="Optional benchmark safeguard check.")
    p_answer.add_argument("-w", "--max-workers", type=int, default=1, help="Max worker threads for offline answer calls.")
    p_answer.add_argument("--mock-llm", action="store_true", default=False, help="Use FakeAnswerLLMClient instead of real API.")
    p_answer.add_argument("--project-root", default=".", help="Path to project root directory.")
    p_answer.add_argument("--print-config", action="store_true", default=False, help="Print effective redacted config snapshot and exit.")

    p_eval = subparsers.add_parser("eval", help="Stage 3 only: Offline evaluate an existing run directory without touching Memory Server.")
    p_eval.add_argument("--run-dir", required=True, dest="run_dir", help="Path to an existing experiment output directory.")
    p_eval.add_argument("-b", "--benchmark", default=None, choices=list_benchmarks(), help="Benchmark dataset matching the predictions.")
    p_eval.add_argument("--metrics", default=None, help=f"Comma-separated answer metrics ({', '.join(list_evaluators())}); defaults to benchmark profile metrics.")
    p_eval.add_argument("-w", "--max-workers", type=int, default=1, help="Max worker threads for concurrent judge evaluation.")
    p_eval.add_argument("--project-root", default=".", help="Path to project root directory.")
    p_eval.add_argument("--print-config", action="store_true", default=False, help="Print effective redacted configuration snapshot and exit.")

    p_agg = subparsers.add_parser("aggregate", help="Aggregate explicit single-benchmark runs into the unified 6-capability micro-average report.")
    p_agg.add_argument("--runs", nargs="+", required=True, help="Explicit run directories covering the 5 suite benchmarks.")
    p_agg.add_argument("--output", default=None, help="Optional output JSON path for the aggregated fusion report.")
    p_agg.add_argument("--diagnostic", action="store_true", default=False, help="Allow non-formal diagnostic report for incomplete/mock/smoke runs.")
    p_agg.add_argument("--project-root", default=".", help="Path to project root directory.")

    parser.set_defaults(subcommand="run")
    return parser


def _build_provider(args: argparse.Namespace) -> MemoryProvider:
    provider_cfg: dict[str, Any] = {}
    if args.method == "http":
        provider_cfg["base_url"] = args.server_url or "http://127.0.0.1:8002"
    elif args.server_url and args.method != "mock":
        provider_cfg["base_url"] = args.server_url
    timeout_seconds = getattr(args, "timeout_seconds", None)
    if timeout_seconds is not None:
        provider_cfg["timeout_seconds"] = timeout_seconds
    api_token = os.environ.get("MEMORY_SERVER_TOKEN", "").strip()
    if api_token:
        provider_cfg["api_token"] = api_token
    return create_provider(args.method, config=provider_cfg)


def _build_reader(args: argparse.Namespace, prof: BenchmarkProfile) -> FrameworkAnswerReader:
    use_fake_llm = bool(getattr(args, "mock_llm", False)) or getattr(args, "method", None) == "mock"
    if not use_fake_llm and not prof.answer_llm.api_key.strip():
        raise ConfigurationError(
            "Missing LLM API key for Answer generation. Please set API_KEY in .env or run with --mock-llm."
        )
    if use_fake_llm:
        return FrameworkAnswerReader(
            client=FakeAnswerLLMClient("mock answer"),
            prompts=prof.prompts,
        )
    return FrameworkAnswerReader(
        client=OpenAICompatibleAnswerLLMClient(prof.answer_llm),
        prompts=prof.prompts,
    )


def _resolve_metrics(metrics_csv: str | None, prof: BenchmarkProfile) -> list[str]:
    if metrics_csv is not None and str(metrics_csv).strip():
        return [m.strip() for m in str(metrics_csv).split(",") if m.strip()]
    return list(prof.default_metrics)


def _run_evaluations(
    *,
    run_dir: Path,
    benchmark_name: str,
    metrics: list[str],
    prof: BenchmarkProfile,
    max_workers: int,
    project_root: Path,
    progress: ExperimentProgress | None = None,
    remove_progress_on_finish: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    for m in metrics:
        if m.strip().lower().replace("-", "_") in {"llm_judge", "judge"} and not prof.judge_llm.api_key.strip():
            raise ConfigurationError(
                "Missing LLM API key for LLM Judge evaluation. Set API_KEY in .env or pass deterministic --metrics (e.g. f1 / exact_match)."
            )

    eval_snapshot = prof.protocol_snapshot()
    summaries = [
        asdict(
            run_artifact_evaluation(
                run_dir=run_dir,
                evaluator=create_evaluator(
                    m,
                    benchmark_name=benchmark_name,
                    llm_props=prof.judge_llm,
                    prompt_props=prof.prompts,
                ),
                expected_benchmark=benchmark_name,
                max_workers=max(1, max_workers),
                protocol_snapshot=eval_snapshot,
                progress=progress,
                remove_progress_on_finish=remove_progress_on_finish,
            )
        )
        for m in metrics
    ]
    native_metric = (
        prof.default_metrics[0]
        if prof.default_metrics and prof.default_metrics[0] in metrics
        else (metrics[0] if metrics else None)
    )
    native_report = (
        build_native_report(
            run_dir,
            metric_name=native_metric,
            project_root=project_root,
            write_file=True,
        )
        if native_metric
        else None
    )
    return summaries, native_report


def _resolve_run_dir(raw_run_dir: str, outputs_root: Path) -> Path:
    run_dir = Path(raw_run_dir)
    if not run_dir.is_dir():
        run_dir = outputs_root / raw_run_dir
    if not run_dir.is_dir():
        raise ConfigurationError(f"Run directory not found: {raw_run_dir}")
    return run_dir


def _handle_answer(args: argparse.Namespace, app_cfg: AppConfig) -> int:
    run_dir = _resolve_run_dir(args.run_dir, app_cfg.outputs_root)
    manifest_file = run_dir / "manifest.json"
    if not manifest_file.is_file():
        raise ConfigurationError(f"manifest.json is missing: {manifest_file}")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    bench_name = args.benchmark or str(manifest.get("benchmark_name") or "locomo")
    prof = app_cfg.profile(bench_name)
    reader = _build_reader(args, prof)
    workers = max(1, args.max_workers)
    with ExperimentProgress() as progress:
        progress.print_line(
            format_run_banner(
                action="answer",
                benchmark=bench_name,
                variant=str(manifest.get("benchmark_variant") or prof.default_variant),
                run_id=str(manifest.get("run_id") or run_dir.name),
                questions=(
                    int(manifest["expected_questions"])
                    if manifest.get("expected_questions") is not None
                    else None
                ),
                workers=workers,
                models=[("answer_model", reader.client.model_name)],
            )
        )
        summary = run_offline_answer(
            run_dir,
            reader,
            expected_benchmark=args.benchmark,
            max_workers=workers,
            answer_protocol_snapshot=prof.protocol_snapshot(),
            progress=progress,
        )
        progress.print_line(
            f"[answer] {bench_name} done: {summary.completed_questions}/{summary.total_questions} questions answered"
        )
    print(json.dumps({"offline_answer": asdict(summary)}, ensure_ascii=False, indent=2, default=str))
    return 1 if summary.failed_conversations else 0


def _judge_error_count(eval_summaries: list[dict[str, Any]]) -> int:
    return sum(
        int(item.get("judge_error_count") or 0) + int(item.get("event_ordering_error_count") or 0)
        for item in eval_summaries
    )


def _warn_undecidable_if_any(eval_summaries: list[dict[str, Any]]) -> None:
    undecidable = sum(int(item.get("undecidable_count") or 0) for item in eval_summaries)
    if undecidable > 0:
        print(
            f"Notice: {undecidable} question(s) routed to UNDECIDABLE (human review needed; excluded from scorable mean).",
            file=sys.stderr,
        )
    eo_errors = sum(int(item.get("event_ordering_error_count") or 0) for item in eval_summaries)
    if eo_errors > 0:
        print(
            f"Notice: {eo_errors} BEAM event_ordering alignment call(s) failed "
            "(recorded in details.event_ordering_metrics.status='error' and marked provisional).",
            file=sys.stderr,
        )


def _format_eval_metrics_summary(eval_summaries: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in eval_summaries:
        name = str(item.get("metric_name") or "metric")
        score = item.get("mean_score")
        score_text = f"{float(score):.4f}" if isinstance(score, (int, float)) else "n/a"
        suffix = "*" if item.get("provisional") else ""
        parts.append(f"{name}={score_text}{suffix}")
    return " ".join(parts)


def _handle_eval(args: argparse.Namespace, app_cfg: AppConfig) -> int:
    run_dir = _resolve_run_dir(args.run_dir, app_cfg.outputs_root)
    manifest_file = run_dir / "manifest.json"
    if not manifest_file.is_file():
        raise ConfigurationError(f"manifest.json is missing: {manifest_file}")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    bench_name = args.benchmark or str(manifest.get("benchmark_name") or "locomo")
    prof = app_cfg.profile(bench_name)
    metrics = _resolve_metrics(args.metrics, prof)
    uses_judge = any(m.strip().lower().replace("-", "_") in {"llm_judge", "judge"} for m in metrics)
    workers = max(1, args.max_workers)

    with ExperimentProgress() as progress:
        progress.print_line(
            format_run_banner(
                action="eval",
                benchmark=bench_name,
                variant=str(manifest.get("benchmark_variant") or prof.default_variant),
                run_id=str(manifest.get("run_id") or run_dir.name),
                questions=(
                    int(manifest["expected_questions"])
                    if manifest.get("expected_questions") is not None
                    else None
                ),
                workers=workers,
                models=[("judge_model", prof.judge_llm.model)] if uses_judge else [("metrics", ",".join(metrics))],
            )
        )
        eval_summaries, native_report = _run_evaluations(
            run_dir=run_dir,
            benchmark_name=bench_name,
            metrics=metrics,
            prof=prof,
            max_workers=args.max_workers,
            project_root=app_cfg.project_root,
            progress=progress,
        )
        progress.print_line(f"[eval] {bench_name} done: {_format_eval_metrics_summary(eval_summaries)}")
    _warn_undecidable_if_any(eval_summaries)
    print(
        json.dumps(
            {"evaluations": eval_summaries, "native_report": native_report},
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    )
    return 1 if _judge_error_count(eval_summaries) > 0 else 0


def _handle_aggregate(args: argparse.Namespace, app_cfg: AppConfig) -> int:
    report = aggregate_suite_runs(
        args.runs,
        project_root=app_cfg.project_root,
        allow_diagnostic=bool(args.diagnostic),
        output_path=args.output,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0


def _execute_single_benchmark(
    *,
    args: argparse.Namespace,
    app_cfg: AppConfig,
    benchmark_name: str,
    variant_override: str | None,
    run_id_override: str | None,
    progress: ExperimentProgress | None = None,
    remove_progress_on_finish: bool = False,
    suite_prefix: str = "",
) -> tuple[dict[str, Any], int]:
    prof = app_cfg.profile(benchmark_name)
    resolved_variant = (
        variant_override
        if variant_override
        else (prof.default_variant if prof.default_variant != "default" else None)
    )
    smoke_enabled = bool(getattr(args, "smoke", False))
    data_root = smoke_fixtures_root() if smoke_enabled else app_cfg.project_root
    adapter = get_adapter(benchmark_name, data_root, variant=resolved_variant)

    # 启动前拒绝在流式 Benchmark 上执行分阶段 ingest/query（防止全量写入后再查过去破坏时序）
    is_streaming = prof.streaming or bool(getattr(adapter, "is_streaming", False))
    if is_streaming and args.subcommand in {"ingest", "query"}:
        raise ConfigurationError(
            f"Benchmark '{benchmark_name}' is a streaming benchmark and does not support "
            f"'{args.subcommand}'. Use 'membridge run -b {benchmark_name}' or offline 'answer'/'eval'."
        )

    is_ingest_resume = args.subcommand == "ingest" and bool(getattr(args, "resume", False))
    if (args.subcommand == "query" or is_ingest_resume) and not args.run_id:
        action_label = "ingest --resume" if is_ingest_resume else "query"
        raise ConfigurationError(
            f"{action_label} requires --run-id from the ingest run, so retrieval/replay hits the same isolation key"
        )

    max_convs = getattr(args, "max_conversations", None)
    max_qs = getattr(args, "max_questions", None)
    max_sess = getattr(args, "max_sessions", None)
    max_t = getattr(args, "max_turns", None)

    limit_load = max_convs
    loaded = adapter.load(limit=limit_load)
    if any(x and x > 0 for x in (max_convs, max_qs, max_sess, max_t)):
        dataset = _slice_dataset(
            loaded,
            smoke=False,
            max_conversations=max_convs,
            max_questions=max_qs,
            max_sessions=max_sess,
            max_turns_per_session=max_t,
        )
    else:
        dataset = loaded

    provider = _build_provider(args)
    reader = _build_reader(args, prof) if args.subcommand in {"run", "query"} else None

    default_run_label = f"smoke_{benchmark_name}" if smoke_enabled else benchmark_name
    run_id = _validate_run_id(run_id_override or generate_run_id(default_run_label, args.method))
    reuses_existing_dir = args.subcommand == "query" or is_ingest_resume
    _prepare_run_directory(
        Path(app_cfg.outputs_root),
        run_id,
        allow_existing=reuses_existing_dir,
    )
    if reuses_existing_dir:
        existing_manifest = Path(app_cfg.outputs_root) / run_id / "manifest.json"
        if not existing_manifest.is_file():
            action_label = "ingest --resume" if is_ingest_resume else "query"
            raise ConfigurationError(
                f"{action_label} cannot use '{Path(app_cfg.outputs_root) / run_id}': prior ingest manifest.json not found."
            )
    run_ctx = RunContext.create(
        run_id=run_id,
        benchmark_name=benchmark_name,
        method_name=args.method,
        model_name=reader.client.model_name if reader else "none",
        output_root=app_cfg.outputs_root,
        ensure_directories=not reuses_existing_dir,
    )
    manifest_file = run_ctx.run_dir / "manifest.json"
    if reuses_existing_dir and manifest_file.is_file():
        try:
            prior_manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            prior_manifest_data = {}
        prior_url = str(prior_manifest_data.get("server_url") or "").strip()
        current_url = str(getattr(args, "server_url", "") or "").strip()
        if prior_url and current_url and prior_url.rstrip("/") != current_url.rstrip("/"):
            action_label = "ingest --resume" if is_ingest_resume else "query"
            print(
                f"Warning: {action_label} --server-url '{redact_url(current_url)}' differs from prior ingest server_url "
                f"'{redact_url(prior_url)}'. Ensure this endpoint still points to the same persisted Memory Server state.",
                file=sys.stderr,
            )

    is_ingest_only = args.subcommand == "ingest"
    is_query_only = args.subcommand == "query"
    dataset_was_truncated = bool(smoke_enabled or max_convs or max_qs or max_sess or max_t)
    policy = PredictionRunPolicy(
        max_workers=max(1, args.max_workers),
        skip_ingest=is_query_only,
        skip_retrieval=is_ingest_only,
        resume_ingest=is_ingest_resume,
        dataset_was_truncated=dataset_was_truncated,
    )
    benchmark_variant = getattr(adapter, "variant", None) or prof.default_variant or "default"
    manifest_extra = {
        "answer_model": prof.answer_llm.model,
        "judge_model": prof.judge_llm.model,
        "prompt_sha256": prof.prompts.prompt_sha256(),
        "git_commit": _git_commit(Path(app_cfg.project_root)),
        "server_url": redact_url(args.server_url),
        "timeout_seconds": getattr(args, "timeout_seconds", None) or 1800.0,
    }
    memory_server_meta = {
        "provider_method": getattr(provider, "method_name", args.method),
        "declared_method": getattr(args, "server_method", None),
        "declared_version": getattr(args, "server_version", None),
    }
    resolved_metrics = _resolve_metrics(getattr(args, "metrics", None), prof) if args.subcommand == "run" else []
    uses_judge = args.subcommand == "run" and any(
        m.strip().lower().replace("-", "_") in {"llm_judge", "judge"} for m in resolved_metrics
    )
    banner_models: list[tuple[str, str]] = []
    if reader is not None:
        banner_models.append(("answer_model", reader.client.model_name))
    if uses_judge:
        banner_models.append(("judge_model", prof.judge_llm.model))

    conv_count = len(dataset.conversations)
    sess_count = sum(len(conv.sessions) for conv in dataset.conversations)
    q_count = sum(len(conv.questions) for conv in dataset.conversations)

    owned_progress = progress is None
    active_progress = ExperimentProgress() if owned_progress else progress
    progress_ctx = active_progress if owned_progress else nullcontext(active_progress)

    with progress_ctx:
        action_name = "smoke" if (smoke_enabled and args.subcommand == "run") else args.subcommand
        if suite_prefix:
            streaming_tag = " streaming" if is_streaming else ""
            active_progress.print_line(
                f"{suite_prefix}{benchmark_name}/{benchmark_variant}{streaming_tag} | "
                f"run_id={run_id} | convs={conv_count} | sessions={sess_count} | questions={q_count}",
                style="cyan",
            )
        else:
            banner = format_run_banner(
                action=action_name,
                benchmark=benchmark_name,
                variant=benchmark_variant,
                run_id=run_id,
                conversations=conv_count,
                sessions=sess_count if not is_query_only else None,
                questions=q_count if not is_ingest_only else None,
                workers=policy.max_workers,
                models=banner_models,
                server_url=args.server_url if args.method != "mock" else "mock://local",
                server_method=memory_server_meta.get("declared_method"),
                server_version=memory_server_meta.get("declared_version"),
                streaming=is_streaming,
                resume=is_ingest_resume,
            )
            active_progress.print_line(banner, style="bold cyan")

        pred_summary = run_predictions(
            dataset,
            provider,
            run_ctx,
            policy=policy,
            answer_reader=reader,
            benchmark_variant=benchmark_variant,
            manifest_extra=manifest_extra,
            protocol_snapshot=prof.protocol_snapshot(),
            shared_baseline=app_cfg.shared_protocol_baseline(),
            memory_server_meta=memory_server_meta,
            is_smoke=smoke_enabled,
            progress=active_progress,
            remove_progress_on_finish=remove_progress_on_finish,
        )

        if args.subcommand == "ingest":
            active_progress.print_line(
                f"{suite_prefix}[ingest] {benchmark_name} finished: "
                f"convs={pred_summary.completed_conversations}/{pred_summary.total_conversations} "
                f"failed={pred_summary.failed_conversations}"
            )
            payload = {
                "ingest_summary": {
                    "run_id": pred_summary.run_id,
                    "dataset_name": pred_summary.dataset_name,
                    "total_conversations": pred_summary.total_conversations,
                    "completed_conversations": pred_summary.completed_conversations,
                    "failed_conversations": pred_summary.failed_conversations,
                    "resumed": bool(pred_summary.metadata.get("resumed", False)),
                    "efficiency_metrics": pred_summary.efficiency_metrics,
                }
            }
            return payload, (1 if pred_summary.failed_conversations else 0)

        if args.subcommand == "query":
            active_progress.print_line(
                f"{suite_prefix}[query] {benchmark_name} finished: "
                f"convs={pred_summary.completed_conversations}/{pred_summary.total_conversations} "
                f"questions={pred_summary.completed_questions}/{pred_summary.total_questions} "
                f"failed={pred_summary.failed_conversations}"
            )
            return {"prediction": asdict(pred_summary)}, (1 if pred_summary.failed_conversations else 0)

        eval_summaries, native_report = _run_evaluations(
            run_dir=run_ctx.run_dir,
            benchmark_name=benchmark_name,
            metrics=resolved_metrics,
            prof=prof,
            max_workers=args.max_workers,
            project_root=app_cfg.project_root,
            progress=active_progress,
            remove_progress_on_finish=remove_progress_on_finish,
        )
        rc = 1 if (pred_summary.failed_conversations or _judge_error_count(eval_summaries) > 0) else 0
        status_word = "done" if rc == 0 else "completed_with_failures"
        active_progress.print_line(
            f"{suite_prefix}[{benchmark_name}] {status_word}: "
            f"convs={pred_summary.completed_conversations}/{pred_summary.total_conversations} "
            f"questions={pred_summary.completed_questions}/{pred_summary.total_questions} "
            f"failed={pred_summary.failed_conversations} "
            f"{_format_eval_metrics_summary(eval_summaries)}",
            style="green" if rc == 0 else "yellow",
        )

    _warn_undecidable_if_any(eval_summaries)
    payload = {
        "prediction": asdict(pred_summary),
        "evaluations": eval_summaries,
        "native_report": native_report,
    }
    return payload, rc


def _handle_run_all(args: argparse.Namespace, app_cfg: AppConfig) -> int:
    if args.subcommand != "run":
        raise ConfigurationError("'-b all' is only supported for the 'run' subcommand.")
    if getattr(args, "variant", None):
        raise ConfigurationError("'-V/--variant' cannot be combined with '-b all'; use variants in configs/suite.yaml.")

    suite_cfg = load_suite_config(app_cfg.project_root)
    smoke_enabled = bool(getattr(args, "smoke", False))
    suite_label = "smoke_suite" if smoke_enabled else "suite"
    base_run_id = _validate_run_id(args.run_id or generate_run_id(suite_label, args.method))
    default_prof = app_cfg.profile("default")
    use_fake_answer = bool(getattr(args, "mock_llm", False)) or args.method == "mock"
    banner_models = [
        ("answer_model", "fake-answer-llm" if use_fake_answer else default_prof.answer_llm.model),
        ("judge_model", default_prof.judge_llm.model),
    ]
    workers = max(1, int(args.max_workers))
    total_benchmarks = len(suite_cfg.benchmarks)
    bench_names = list(suite_cfg.benchmarks.keys())

    benchmark_results: dict[str, Any] = {}
    run_dirs: list[Path] = []
    any_failure = False
    completed_clean = 0
    failed_benches = 0

    with ExperimentProgress() as progress:
        progress.print_line(
            format_run_banner(
                action="smoke-suite" if smoke_enabled else "suite",
                benchmark=f"all ({', '.join(bench_names)})",
                variant=suite_cfg.suite_name,
                run_id=base_run_id,
                workers=workers,
                models=banner_models,
                server_url=args.server_url if args.method != "mock" else "mock://local",
                server_method=getattr(args, "server_method", None),
                server_version=getattr(args, "server_version", None),
            ),
            style="bold cyan",
        )
        suite_task = progress.begin_stage(
            "MemBridge Suite",
            total=total_benchmarks,
            meta=f"pending={total_benchmarks} workers={workers}",
        )
        suite_finished_normally = False
        try:
            for idx, (bench_name, spec) in enumerate(suite_cfg.benchmarks.items(), start=1):
                bench_run_id = f"{base_run_id}__{bench_name}"
                progress.update_stage(
                    suite_task,
                    meta=f"running={bench_name} ok={completed_clean} fail={failed_benches}",
                )
                payload, rc = _execute_single_benchmark(
                    args=args,
                    app_cfg=app_cfg,
                    benchmark_name=bench_name,
                    variant_override=spec.variant,
                    run_id_override=bench_run_id,
                    progress=progress,
                    remove_progress_on_finish=True,
                    suite_prefix=f"[{idx}/{total_benchmarks}] ",
                )
                benchmark_results[bench_name] = payload
                run_dirs.append(Path(app_cfg.outputs_root) / bench_run_id)
                if rc == 0:
                    completed_clean += 1
                    progress.update_stage(
                        suite_task,
                        advance=1,
                        meta=f"done={bench_name} ok={completed_clean} fail={failed_benches}",
                    )
                else:
                    any_failure = True
                    failed_benches += 1
                    progress.update_stage(
                        suite_task,
                        advance=0,
                        meta=f"failed={bench_name} ok={completed_clean} fail={failed_benches}",
                        force_plain=True,
                    )
            suite_finished_normally = True
        finally:
            remaining = max(0, total_benchmarks - completed_clean - failed_benches)
            suite_parts: list[str] = []
            if failed_benches > 0:
                suite_parts.append(f"fail={failed_benches}")
            if remaining > 0:
                suite_parts.append(f"remaining={remaining}")
            progress.finish_stage(
                suite_task,
                status=(
                    "interrupted"
                    if not suite_finished_normally
                    else ("completed_with_failures" if any_failure else "completed")
                ),
                meta=" ".join(suite_parts),
            )

        is_mock = (args.method == "mock") or bool(getattr(args, "mock_llm", False))
        truncated = bool(
            smoke_enabled
            or getattr(args, "max_conversations", None)
            or getattr(args, "max_questions", None)
            or getattr(args, "max_sessions", None)
            or getattr(args, "max_turns", None)
        )
        agg_out = Path(app_cfg.outputs_root) / f"{base_run_id}_aggregate.json"
        fusion_report = aggregate_suite_runs(
            run_dirs,
            project_root=app_cfg.project_root,
            allow_diagnostic=smoke_enabled or is_mock or truncated or any_failure,
            output_path=agg_out,
        )
        overall_micro = fusion_report.get("overall_micro_score")
        micro_text = f"{float(overall_micro):.4f}" if isinstance(overall_micro, (int, float)) else "n/a"
        mode_tag = "formal" if fusion_report.get("formal_eligible") else "diagnostic/provisional"
        try:
            display_agg = str(agg_out.resolve().relative_to(Path(app_cfg.project_root).expanduser().resolve()))
        except ValueError:
            display_agg = str(agg_out)
        progress.print_line(
            f"[suite] aggregate ({mode_tag}): overall_micro={micro_text} "
            f"scored={fusion_report.get('question_counts', {}).get('scored_mapped_questions')}/"
            f"{fusion_report.get('question_counts', {}).get('expected_mapped_questions')} -> {display_agg}",
            style="bold green" if not any_failure else "bold yellow",
        )
    print(
        json.dumps(
            {
                "suite_run_id": base_run_id,
                "benchmarks": benchmark_results,
                "fusion_report": fusion_report,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    )
    return 1 if any_failure else 0


def main(argv: list[str] | None = None) -> int:
    """解析命令行参数并调度执行对应的阶段流水线或聚合命令。"""
    raw_args = list(sys.argv[1:] if argv is None else argv)

    if raw_args and raw_args[0] not in (_SUBCOMMANDS | {"-h", "--help"}):
        raw_args = ["run"] + raw_args
    elif not raw_args:
        raw_args = ["run"]

    parser = _build_parser()
    args = parser.parse_args(raw_args)

    try:
        app_cfg = load_app_config(args.project_root)

        if getattr(args, "print_config", False):
            target_bench = getattr(args, "benchmark", None)
            snapshot_target = None if target_bench in {None, "all"} else target_bench
            print(
                json.dumps(
                    app_cfg.redacted_snapshot(snapshot_target),
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                )
            )
            return 0

        if args.subcommand == "eval":
            return _handle_eval(args, app_cfg)
        if args.subcommand == "answer":
            return _handle_answer(args, app_cfg)
        if args.subcommand == "aggregate":
            return _handle_aggregate(args, app_cfg)

        if args.benchmark == "all":
            return _handle_run_all(args, app_cfg)

        payload, rc = _execute_single_benchmark(
            args=args,
            app_cfg=app_cfg,
            benchmark_name=args.benchmark,
            variant_override=getattr(args, "variant", None),
            run_id_override=args.run_id,
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return rc

    except KeyboardInterrupt:
        print("\nAborted by user.", file=sys.stderr)
        return 130
    except (MemoryBenchmarkError, RuntimeError, OSError) as exc:
        print(f"Error: {sanitize_log_text(exc, max_len=600)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
