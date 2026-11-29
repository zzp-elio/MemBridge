"""标准化预测运行器 (Prediction Runner)。

串联 MemBridge 的核心数据流闭环：
1. [Ingest (Session)] 遍历 `Conversation.sessions`，携带 `isolation_key` 调用
   `MemoryProvider.ingest(IngestRequest(isolation_key, session))` 并校验 `Result.code == 200`；
2. [Retrieve] 针对每个公开 `Question`，携带 `isolation_key` 调用
   `MemoryProvider.retrieve(RetrieveRequest(...))` 获取 `Result[RetrievePayload]`（含 `formatted_memory`）；
3. [Black-Box Efficiency] 客观统计客户端可测量的三大黑盒效率指标：
   - `ingest_latency_ms`（记忆构建耗时）
   - `retrieve_latency_ms`（记忆检索耗时）
   - `retrieved_context_tokens`（检索返回的 `formatted_memory` Token 长度）
4. [Answer] 由框架统一 `FrameworkAnswerReader` 基于 `formatted_memory` 生成回答，
   并将公开预测与私有标签物理分流落盘。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from memory_benchmark.core import (
    AnswerPromptResult,
    AnswerResult,
    ConfigurationError,
    Conversation,
    Dataset,
    DatasetValidationError,
    IngestRequest,
    MemoryProvider,
    PromptMessage,
    Question,
    RetrievePayload,
    RetrieveRequest,
)
from memory_benchmark.readers.answer import FakeAnswerLLMClient, FrameworkAnswerReader
from memory_benchmark.storage import (
    ExperimentPaths,
    JsonlWriter,
    RunContext,
    atomic_write_json,
    atomic_write_jsonl,
    file_sha256,
    read_jsonl,
)
from memory_benchmark.utils.run_logger import (
    ExperimentProgress,
    RunLogger,
    sanitize_log_text,
)


def default_isolation_key(run_id: str, conversation_id: str) -> str:
    """生成单段 Conversation 的默认记忆隔离键。"""
    return f"{run_id}_{conversation_id}"


def count_context_tokens(text: str) -> tuple[int, str]:
    """统计检索返回的 `formatted_memory` 的 Token 数量，并标出计数方法。"""
    if not text or not text.strip():
        return 0, "empty"
    try:
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text)), "tiktoken:cl100k_base"
    except Exception:
        return len(text.split()), "whitespace_split"


@dataclass(frozen=True)
class PredictionRunPolicy:
    """控制一次回复生成运行的调度策略。"""

    max_workers: int = 1
    conversation_ids: tuple[str, ...] | None = None
    question_limit_per_conversation: int | None = None
    max_new_conversations: int | None = None
    skip_ingest: bool = False
    skip_retrieval: bool = False
    resume_ingest: bool = False
    isolation_prefix: str | None = None
    dataset_was_truncated: bool = False

    def __post_init__(self) -> None:
        if self.max_workers < 1:
            raise ConfigurationError("Prediction max_workers must be at least 1")
        if (
            self.question_limit_per_conversation is not None
            and self.question_limit_per_conversation < 1
        ):
            raise ConfigurationError(
                "question_limit_per_conversation must be at least 1"
            )
        if self.resume_ingest and (self.skip_ingest or not self.skip_retrieval):
            raise ConfigurationError(
                "resume_ingest is only supported for static ingest (skip_retrieval=True, skip_ingest=False)"
            )


@dataclass(frozen=True)
class PredictionRunSummary:
    """一次回复生成运行的机器可读摘要（含三大黑盒效率指标）。"""

    run_id: str
    dataset_name: str
    total_conversations: int
    completed_conversations: int
    total_questions: int
    completed_questions: int
    prediction_path: str
    private_label_path: str
    summary_path: str
    efficiency_metrics: dict[str, float] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    failed_conversations: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class _ConversationExecutionResult:
    index: int
    conv_id: str
    prediction_records: list[dict[str, Any]]
    answer_prompt_records: list[dict[str, Any]]
    ingest_latencies_ms: list[float]
    server_ingest_latencies_ms: list[float | None]
    retrieve_latencies_ms: list[float]
    server_retrieve_latencies_ms: list[float | None]
    context_tokens: list[int]
    context_token_methods: list[str]
    status_entry: dict[str, Any]


_DEDUPED_INGEST_MESSAGES = frozenset({"already processed", "duplicate ingest ignored"})


def _execute_single_conversation(
    *,
    index: int,
    conversation: Conversation,
    questions: list[Question],
    run_id: str,
    provider: MemoryProvider,
    answer_reader: FrameworkAnswerReader | None,
    unified_prompt_builder: (
        Callable[[Question, RetrievePayload], AnswerPromptResult] | None
    ),
    prediction_transform: Callable[[AnswerResult], AnswerResult] | None,
    skip_ingest: bool = False,
    skip_retrieval: bool = False,
    isolation_prefix: str | None = None,
    logger: RunLogger,
    on_session_done: Callable[[str, str, float, float | None, bool], None] | None = None,
    on_question_done: Callable[[str, str, float, int], None] | None = None,
) -> _ConversationExecutionResult:
    conv_id = conversation.conversation_id
    effective_run_id = isolation_prefix or run_id
    isolation_key = default_isolation_key(effective_run_id, conv_id)
    conv_ingest_latencies: list[float] = []
    server_ingest_latencies: list[float | None] = []
    pred_records: list[dict[str, Any]] = []
    prompt_records: list[dict[str, Any]] = []
    ret_latencies: list[float] = []
    server_ret_latencies: list[float | None] = []
    ctx_tokens_list: list[int] = []
    token_methods: list[str] = []

    # 整理 questions：按 after_session_id 分组，严格拒绝未知 session 引用
    session_questions: dict[str, list[Question]] = {}
    trailing_questions: list[Question] = []
    valid_session_ids = {s.session_id for s in conversation.sessions}
    for q in questions:
        if q.after_session_id is not None:
            if not q.after_session_id.strip() or q.after_session_id not in valid_session_ids:
                raise DatasetValidationError(
                    f"{q.question_id}: unknown after_session_id '{q.after_session_id}'"
                )
            session_questions.setdefault(q.after_session_id, []).append(q)
        else:
            trailing_questions.append(q)

    def _handle_questions(q_list: list[Question]) -> None:
        if skip_retrieval:
            return
        for question in q_list:
            (
                pred_record,
                prompt_record,
                ret_latency_ms,
                server_ret_latency_ms,
                ctx_tokens,
                token_method,
            ) = _retrieve_and_answer_question(
                question=question,
                isolation_key=isolation_key,
                provider=provider,
                answer_reader=answer_reader,
                unified_prompt_builder=unified_prompt_builder,
                prediction_transform=prediction_transform,
            )
            pred_records.append(pred_record)
            prompt_records.append(prompt_record)
            ret_latencies.append(ret_latency_ms)
            server_ret_latencies.append(server_ret_latency_ms)
            ctx_tokens_list.append(ctx_tokens)
            token_methods.append(token_method)
            if on_question_done is not None:
                on_question_done(conv_id, question.question_id, ret_latency_ms, ctx_tokens)

    if not skip_ingest:
        for session in conversation.sessions:
            request = IngestRequest(
                isolation_key=isolation_key,
                session=session,
            )
            start = time.perf_counter()
            result = provider.ingest(request)
            wall_ms = (time.perf_counter() - start) * 1000.0
            if not result.is_success:
                err_detail = sanitize_log_text(result.message)
                logger.log_event(
                    "session_failed",
                    {
                        "conversation_id": conv_id,
                        "session_id": session.session_id,
                        "code": result.code,
                        "error": err_detail,
                    },
                    level="ERROR",
                )
                logger.error(
                    f"Ingest failed conversation={conv_id} session={session.session_id} "
                    f"code={result.code}: {err_detail}",
                    to_console=False,
                )
                raise RuntimeError(
                    f"Ingest failed with code={result.code} for session '{session.session_id}': {result.message}"
                )
            msg_norm = str(result.message or "").strip().lower()
            deduped = msg_norm in _DEDUPED_INGEST_MESSAGES
            conv_ingest_latencies.append(wall_ms)
            server_ingest_latencies.append(result.latency_ms)
            if on_session_done is not None:
                on_session_done(conv_id, session.session_id, wall_ms, result.latency_ms, deduped)

            # 若当前 session 存在挂载题目（流式穿插模式），立即执行检索答题
            if session.session_id in session_questions:
                _handle_questions(session_questions[session.session_id])
    else:
        conv_ingest_latencies = [0.0]
        server_ingest_latencies = [None]
        for s_qs in session_questions.values():
            trailing_questions.extend(s_qs)

    # 执行尾部未绑定具体 session 的全局题目（LoCoMo、LongMemEval、MemBench 等）
    _handle_questions(trailing_questions)

    status_entry = {
        "status": "completed",
        "session_count": len(conversation.sessions),
        "total_ingest_latency_ms": round(sum(conv_ingest_latencies), 3),
    }
    return _ConversationExecutionResult(
        index=index,
        conv_id=conv_id,
        prediction_records=pred_records,
        answer_prompt_records=prompt_records,
        ingest_latencies_ms=conv_ingest_latencies,
        server_ingest_latencies_ms=server_ingest_latencies,
        retrieve_latencies_ms=ret_latencies,
        server_retrieve_latencies_ms=server_ret_latencies,
        context_tokens=ctx_tokens_list,
        context_token_methods=token_methods,
        status_entry=status_entry,
    )


def compute_question_set_sha256_from_public_records(
    records: Sequence[dict[str, Any]],
) -> str:
    """从公开题目记录（`public_questions.jsonl` 格式）计算标准化题目集合指纹。"""
    items: list[dict[str, Any]] = []
    for row in records:
        raw_options = row.get("options") or {}
        norm_options = (
            {str(k): str(v) for k, v in sorted(raw_options.items())}
            if isinstance(raw_options, dict)
            else {}
        )
        raw_text = row["question_text"] if "question_text" in row else row.get("text")
        items.append(
            {
                "conversation_id": str(row.get("conversation_id") or ""),
                "question_id": str(row.get("question_id") or ""),
                "category": row.get("category"),
                "capability": row.get("capability"),
                "after_session_id": row.get("after_session_id"),
                "text": str(raw_text or ""),
                "question_time": row.get("question_time"),
                "options": norm_options,
            }
        )
    encoded = json.dumps(items, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_question_set_sha256(
    conversations: list[Conversation],
    selected_questions: dict[str, list[Question]],
) -> str:
    """计算目标题目集合的身份指纹（含 options），用于静态复用核验与融合范围一致性校验。"""
    records: list[dict[str, Any]] = []
    for conv in conversations:
        for q in selected_questions[conv.conversation_id]:
            cap = q.capability.value if hasattr(q.capability, "value") else q.capability
            records.append(
                {
                    "conversation_id": conv.conversation_id,
                    "question_id": q.question_id,
                    "category": q.category,
                    "capability": cap,
                    "after_session_id": q.after_session_id,
                    "question_text": q.text,
                    "question_time": q.question_time,
                    "options": dict(q.options or {}),
                }
            )
    return compute_question_set_sha256_from_public_records(records)


def compute_dataset_sha256(
    conversations: list[Conversation],
    selected_questions: dict[str, list[Question]],
) -> str:
    """计算静态数据集完整内容指纹（覆盖 Session/Turn 内容与时间及 Question/options）。"""
    payload = {
        "conversations": [
            {
                "conversation_id": conv.conversation_id,
                "sessions": [
                    {
                        "session_id": sess.session_id,
                        "session_time": sess.session_time,
                        "start_time": sess.start_time,
                        "end_time": sess.end_time,
                        "turns": [
                            {
                                "turn_id": turn.turn_id,
                                "speaker": turn.speaker,
                                "content": turn.content,
                                "turn_time": turn.turn_time,
                            }
                            for turn in sess.turns
                        ],
                    }
                    for sess in conv.sessions
                ],
            }
            for conv in conversations
        ],
        "question_set_sha256": compute_question_set_sha256(
            conversations, selected_questions
        ),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _verify_prior_ingest_identity(
    *,
    action: str,
    paths: ExperimentPaths,
    run_id: str,
    dataset_name: str,
    benchmark_variant: str,
    dataset_sha256: str,
    question_set_sha256: str,
    expected_conversations: int,
    expected_questions: int,
    provider_method: str,
    memory_server_meta: dict[str, Any] | None,
    is_smoke: bool,
    dataset_was_truncated: bool,
    isolation_prefix: str | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """校验复用或重发已有静态 `ingest` 目录前的数据与服务声明身份一致性。"""
    if not paths.manifest_path.is_file():
        raise ConfigurationError(
            f"{action} cannot reuse '{paths.run_dir}': prior ingest manifest.json not found. Run 'ingest' first."
        )
    try:
        prior_manifest = json.loads(paths.manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(
            f"{action} cannot verify '{paths.run_dir}': invalid manifest.json ({exc})"
        ) from exc
    if not isinstance(prior_manifest, dict):
        raise ConfigurationError(
            f"{action} cannot verify '{paths.run_dir}': manifest.json must be a JSON object"
        )

    prior_run_id = prior_manifest.get("run_id")
    if prior_run_id and str(prior_run_id) != str(run_id):
        raise ConfigurationError(
            f"{action} ingest mismatch: manifest run_id is '{prior_run_id}', expected '{run_id}'"
        )
    if prior_manifest.get("benchmark_name") != dataset_name:
        raise ConfigurationError(
            f"{action} ingest mismatch: manifest benchmark is '{prior_manifest.get('benchmark_name')}', expected '{dataset_name}'"
        )
    if prior_manifest.get("benchmark_variant") != benchmark_variant:
        raise ConfigurationError(
            f"{action} ingest mismatch: manifest variant is '{prior_manifest.get('benchmark_variant')}', expected '{benchmark_variant}'"
        )
    if bool(prior_manifest.get("is_smoke")) != bool(is_smoke):
        raise ConfigurationError(
            f"{action} ingest mismatch: smoke mode differs from prior ingest run"
        )
    if bool(prior_manifest.get("dataset_was_truncated")) != bool(dataset_was_truncated):
        raise ConfigurationError(
            f"{action} ingest mismatch: dataset truncation / subset flags differ from prior ingest run"
        )
    prior_exp_convs = prior_manifest.get("expected_conversations")
    if prior_exp_convs is not None and int(prior_exp_convs) != int(expected_conversations):
        raise ConfigurationError(
            f"{action} ingest mismatch: manifest expected_conversations={prior_exp_convs}, got {expected_conversations}"
        )
    prior_exp_qs = prior_manifest.get("expected_questions")
    if prior_exp_qs is not None and int(prior_exp_qs) != int(expected_questions):
        raise ConfigurationError(
            f"{action} ingest mismatch: manifest expected_questions={prior_exp_qs}, got {expected_questions}"
        )
    if (prior_manifest.get("isolation_prefix") or None) != (isolation_prefix or None):
        raise ConfigurationError(
            f"{action} ingest mismatch: isolation_prefix differs from prior ingest run"
        )
    prior_q_sha = prior_manifest.get("question_set_sha256")
    if not prior_q_sha or prior_q_sha != question_set_sha256:
        raise ConfigurationError(
            f"{action} ingest mismatch: dataset question set differs from prior ingest run"
        )
    prior_d_sha = prior_manifest.get("dataset_sha256")
    if not prior_d_sha or prior_d_sha != dataset_sha256:
        raise ConfigurationError(
            f"{action} ingest mismatch: dataset session/turn contents or timestamps differ from prior ingest run"
        )

    prior_server = prior_manifest.get("memory_server")
    if not isinstance(prior_server, dict):
        prior_server = {}
    actual_provider_method = str(provider_method or "").strip()
    prior_provider_method = str(
        prior_server.get("provider_method") or prior_manifest.get("method_name") or ""
    ).strip()
    if prior_provider_method and actual_provider_method != prior_provider_method:
        raise ConfigurationError(
            f"{action} provider mismatch: prior ingest used '{prior_provider_method}', got '{actual_provider_method}'"
        )

    prior_declared_method = str(prior_server.get("declared_method") or "undeclared")
    prior_declared_version = str(prior_server.get("declared_version") or "undeclared")
    requested_meta = dict(memory_server_meta or {})
    req_method = requested_meta.get("declared_method")
    req_version = requested_meta.get("declared_version")

    if req_method is not None and str(req_method).strip():
        resolved_method = str(req_method).strip()
        if resolved_method != prior_declared_method:
            raise ConfigurationError(
                f"{action} --server-method conflict: prior ingest declared '{prior_declared_method}', "
                f"but {action} specified '{resolved_method}'"
            )
    else:
        resolved_method = prior_declared_method

    if req_version is not None and str(req_version).strip():
        resolved_version = str(req_version).strip()
        if resolved_version != prior_declared_version:
            raise ConfigurationError(
                f"{action} --server-version conflict: prior ingest declared '{prior_declared_version}', "
                f"but {action} specified '{resolved_version}'"
            )
    else:
        resolved_version = prior_declared_version

    return prior_manifest, {
        "declared_method": resolved_method,
        "declared_version": resolved_version,
    }


def _verify_prior_ingest_for_query(
    *,
    paths: ExperimentPaths,
    run_id: str,
    dataset_name: str,
    benchmark_variant: str,
    dataset_sha256: str,
    question_set_sha256: str,
    conversations: list[Conversation],
    expected_questions: int,
    provider_method: str,
    memory_server_meta: dict[str, Any] | None,
    is_smoke: bool,
    dataset_was_truncated: bool,
    isolation_prefix: str | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """静态 query 复用已有 ingest 空间前的本地产物一致性校验。

    注意：本检查可保证 ingest 已完成且本地会话/问题集合与声明一致；无法独立证明远程服务内部状态。
    """
    prior_manifest, server_meta = _verify_prior_ingest_identity(
        action="query",
        paths=paths,
        run_id=run_id,
        dataset_name=dataset_name,
        benchmark_variant=benchmark_variant,
        dataset_sha256=dataset_sha256,
        question_set_sha256=question_set_sha256,
        expected_conversations=len(conversations),
        expected_questions=expected_questions,
        provider_method=provider_method,
        memory_server_meta=memory_server_meta,
        is_smoke=is_smoke,
        dataset_was_truncated=dataset_was_truncated,
        isolation_prefix=isolation_prefix,
    )
    if not paths.conversation_status_path.is_file():
        raise ConfigurationError(
            f"query cannot reuse '{paths.run_dir}': conversation_status.json not found. Run 'ingest' first."
        )

    ingest_stage = (prior_manifest.get("stages") or {}).get("ingest")
    if not isinstance(ingest_stage, dict) or ingest_stage.get("status") != "completed":
        status_val = ingest_stage.get("status") if isinstance(ingest_stage, dict) else None
        raise ConfigurationError(
            f"query cannot reuse '{paths.run_dir}': prior ingest stage status is '{status_val}'"
        )

    status_map = json.loads(paths.conversation_status_path.read_text(encoding="utf-8"))
    incomplete = [
        conv.conversation_id
        for conv in conversations
        if (status_map.get(conv.conversation_id) or {}).get("status") != "completed"
    ]
    if incomplete:
        raise ConfigurationError(
            f"query cannot reuse '{paths.run_dir}': conversations not completed during ingest: {', '.join(incomplete[:5])}"
        )
    return prior_manifest, server_meta


def _verify_prior_ingest_for_resume(
    *,
    paths: ExperimentPaths,
    run_id: str,
    dataset_name: str,
    benchmark_variant: str,
    dataset_sha256: str,
    question_set_sha256: str,
    conversations: list[Conversation],
    expected_questions: int,
    provider_method: str,
    memory_server_meta: dict[str, Any] | None,
    is_smoke: bool,
    dataset_was_truncated: bool,
    isolation_prefix: str | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """静态 `ingest --resume` 重发前的身份与未完成状态校验。"""
    prior_manifest, server_meta = _verify_prior_ingest_identity(
        action="ingest --resume",
        paths=paths,
        run_id=run_id,
        dataset_name=dataset_name,
        benchmark_variant=benchmark_variant,
        dataset_sha256=dataset_sha256,
        question_set_sha256=question_set_sha256,
        expected_conversations=len(conversations),
        expected_questions=expected_questions,
        provider_method=provider_method,
        memory_server_meta=memory_server_meta,
        is_smoke=is_smoke,
        dataset_was_truncated=dataset_was_truncated,
        isolation_prefix=isolation_prefix,
    )
    if bool(prior_manifest.get("streaming")):
        raise ConfigurationError(
            f"ingest --resume cannot resume '{paths.run_dir}': streaming benchmarks do not support staged ingest"
        )
    if str(prior_manifest.get("run_mode") or "") != "ingest":
        raise ConfigurationError(
            f"ingest --resume only supports incomplete 'ingest' runs, got run_mode='{prior_manifest.get('run_mode')}'"
        )

    stages = prior_manifest.get("stages") or {}
    if not isinstance(stages, dict):
        stages = {}
    post_ingest_stages = [name for name in ("query", "answer", "eval") if name in stages]
    if post_ingest_stages:
        raise ConfigurationError(
            f"ingest --resume refuses '{paths.run_dir}': downstream stages already exist ({', '.join(post_ingest_stages)})"
        )
    if paths.method_predictions_path.is_file() and paths.method_predictions_path.read_text(encoding="utf-8").strip():
        raise ConfigurationError(
            f"ingest --resume refuses '{paths.run_dir}': prediction artifacts already exist"
        )
    if paths.answer_prompts_path.is_file() and paths.answer_prompts_path.read_text(encoding="utf-8").strip():
        raise ConfigurationError(
            f"ingest --resume refuses '{paths.run_dir}': answer prompt artifacts already exist"
        )

    ingest_stage = stages.get("ingest")
    if isinstance(ingest_stage, dict) and ingest_stage.get("status") == "completed":
        raise ConfigurationError(
            f"ingest --resume refused: '{paths.run_dir}' already completed ingest. Run 'query' instead."
        )

    return prior_manifest, server_meta


def run_predictions(
    dataset: Dataset,
    provider: MemoryProvider,
    run_context: RunContext,
    policy: PredictionRunPolicy | None = None,
    *,
    answer_reader: FrameworkAnswerReader | None = None,
    unified_prompt_builder: (
        Callable[[Question, RetrievePayload], AnswerPromptResult] | None
    ) = None,
    prediction_transform: Callable[[AnswerResult], AnswerResult] | None = None,
    benchmark_variant: str = "default",
    manifest_extra: dict[str, Any] | None = None,
    protocol_snapshot: dict[str, Any] | None = None,
    shared_baseline: dict[str, Any] | None = None,
    memory_server_meta: dict[str, Any] | None = None,
    is_smoke: bool = False,
    run_mode: str | None = None,
    progress: ExperimentProgress | None = None,
    remove_progress_on_finish: bool = False,
) -> PredictionRunSummary:
    """执行 `Ingest(Session) -> Retrieve -> Answer` 全流程，按 Conversation 完成即时落盘。"""

    active_policy = policy or PredictionRunPolicy()
    selected_conversations = _select_conversations(dataset, active_policy)
    selected_questions = _select_questions(selected_conversations, active_policy)

    is_streaming = bool(dataset.metadata.get("streaming")) or any(
        q.after_session_id is not None
        for qs in selected_questions.values()
        for q in qs
    )
    if is_streaming and (active_policy.skip_ingest or active_policy.skip_retrieval or active_policy.resume_ingest):
        raise ConfigurationError(
            "Streaming benchmark with after_session_id does not support split ingest/query stages or ingest --resume; "
            "use interleaved 'run' or offline evaluation."
        )

    paths = ExperimentPaths(run_dir=Path(run_context.run_dir).resolve())
    question_set_sha256 = compute_question_set_sha256(selected_conversations, selected_questions)
    dataset_sha256 = compute_dataset_sha256(selected_conversations, selected_questions)
    expected_questions_count = sum(len(qs) for qs in selected_questions.values())

    prior_manifest: dict[str, Any] | None = None
    effective_server_meta = dict(memory_server_meta or {})
    effective_provider_method = str(
        getattr(provider, "method_name", None) or run_context.method_name or ""
    )
    if active_policy.skip_ingest:
        prior_manifest, inherited_server_meta = _verify_prior_ingest_for_query(
            paths=paths,
            run_id=run_context.run_id,
            dataset_name=dataset.dataset_name,
            benchmark_variant=benchmark_variant,
            dataset_sha256=dataset_sha256,
            question_set_sha256=question_set_sha256,
            conversations=selected_conversations,
            expected_questions=expected_questions_count,
            provider_method=effective_provider_method,
            memory_server_meta=effective_server_meta,
            is_smoke=is_smoke,
            dataset_was_truncated=active_policy.dataset_was_truncated,
            isolation_prefix=active_policy.isolation_prefix,
        )
        effective_server_meta.update(inherited_server_meta)
    elif active_policy.resume_ingest:
        prior_manifest, inherited_server_meta = _verify_prior_ingest_for_resume(
            paths=paths,
            run_id=run_context.run_id,
            dataset_name=dataset.dataset_name,
            benchmark_variant=benchmark_variant,
            dataset_sha256=dataset_sha256,
            question_set_sha256=question_set_sha256,
            conversations=selected_conversations,
            expected_questions=expected_questions_count,
            provider_method=effective_provider_method,
            memory_server_meta=effective_server_meta,
            is_smoke=is_smoke,
            dataset_was_truncated=active_policy.dataset_was_truncated,
            isolation_prefix=active_policy.isolation_prefix,
        )
        effective_server_meta.update(inherited_server_meta)

    paths = ExperimentPaths.create(run_context.run_dir)
    _write_question_artifacts(
        paths=paths,
        conversations=selected_conversations,
        selected_questions=selected_questions,
    )

    is_mock_client = bool(
        answer_reader is not None and isinstance(answer_reader.client, FakeAnswerLLMClient)
    )
    is_mock = bool(
        run_context.method_name == "mock"
        or getattr(provider, "method_name", "") == "mock"
        or is_mock_client
        or (manifest_extra or {}).get("is_mock", False)
    )
    resolved_mode = run_mode or (
        "ingest"
        if active_policy.skip_retrieval
        else (
            "query"
            if active_policy.skip_ingest
            else ("smoke" if is_smoke else "run")
        )
    )

    manifest = _build_manifest(
        run_context=run_context,
        dataset=dataset,
        benchmark_variant=benchmark_variant,
        policy=active_policy,
        dataset_sha256=dataset_sha256,
        question_set_sha256=question_set_sha256,
        expected_conversations=len(selected_conversations),
        expected_questions=sum(len(qs) for qs in selected_questions.values()),
        is_streaming=is_streaming,
        is_smoke=is_smoke,
        is_mock=is_mock,
        run_mode=resolved_mode,
        manifest_extra=manifest_extra,
        protocol_snapshot=protocol_snapshot,
        shared_baseline=shared_baseline,
        memory_server_meta=effective_server_meta,
        provider=provider,
        prior_manifest=prior_manifest,
    )
    atomic_write_json(paths.manifest_path, manifest)

    conversation_status: dict[str, dict[str, Any]] = {
        conv.conversation_id: {"status": "pending"} for conv in selected_conversations
    }
    atomic_write_json(paths.conversation_status_path, conversation_status)

    skip_ingest = active_policy.skip_ingest
    skip_retrieval = active_policy.skip_retrieval
    isolation_prefix = active_policy.isolation_prefix

    if not skip_retrieval:
        atomic_write_jsonl(paths.method_predictions_path, ())
        atomic_write_jsonl(paths.answer_prompts_path, ())
    pred_writer = JsonlWriter(paths.method_predictions_path) if not skip_retrieval else None
    prompt_writer = JsonlWriter(paths.answer_prompts_path) if not skip_retrieval else None

    logger = RunLogger(paths.logs_dir)
    indexed_conversations = list(enumerate(selected_conversations))
    conv_results: list[_ConversationExecutionResult] = []
    first_error: Exception | None = None
    completed_conversations = 0
    failed_conversations = 0

    total_sessions = sum(len(conv.sessions) for conv in selected_conversations)
    total_questions = sum(len(selected_questions[conv.conversation_id]) for conv in selected_conversations)
    state_lock = threading.Lock()
    active_workers = 0
    confirmed_sessions = 0
    deduped_sessions = 0
    completed_questions = 0
    max_workers_cfg = active_policy.max_workers
    bench_label = dataset.dataset_name

    owned_progress = progress is None
    active_progress = ExperimentProgress() if owned_progress else progress
    logger.attach_progress(active_progress)

    prev_on_retry = getattr(provider, "on_retry", None)
    has_on_retry = hasattr(provider, "on_retry")

    def _http_retry_callback(info: dict[str, Any]) -> None:
        endpoint = str(info.get("endpoint") or "/")
        attempt = info.get("attempt")
        max_attempts = info.get("max_attempts")
        wait_seconds = info.get("wait_seconds")
        reason = sanitize_log_text(info.get("reason") or "")
        logger.log_event(
            "http_retry",
            {
                "endpoint": endpoint,
                "attempt": attempt,
                "next_attempt": info.get("next_attempt"),
                "max_attempts": max_attempts,
                "wait_seconds": wait_seconds,
                "reason": reason,
            },
            level="WARNING",
        )
        logger.warning(
            f"HTTP retry {endpoint} attempt {attempt}/{max_attempts} in {wait_seconds}s: {reason}",
            to_console=True,
        )
        if callable(prev_on_retry):
            prev_on_retry(info)

    logger.log_event(
        "run_started",
        {
            "run_id": run_context.run_id,
            "run_mode": resolved_mode,
            "benchmark_name": dataset.dataset_name,
            "benchmark_variant": benchmark_variant,
            "streaming": is_streaming,
            "resume_ingest": active_policy.resume_ingest,
            "skip_ingest": skip_ingest,
            "skip_retrieval": skip_retrieval,
            "conversations": len(selected_conversations),
            "sessions": total_sessions,
            "questions": total_questions,
            "max_workers": max_workers_cfg,
            "server_url": (manifest_extra or {}).get("server_url"),
            "answer_model": run_context.model_name,
        },
    )
    logger.info(
        f"Prediction stage started: run_id={run_context.run_id} benchmark={bench_label}/{benchmark_variant} "
        f"mode={resolved_mode} streaming={is_streaming} convs={len(selected_conversations)} "
        f"sessions={total_sessions} questions={total_questions} workers={max_workers_cfg}",
        to_console=False,
    )

    ingest_task = None
    qa_task = None

    def _stage_meta(*, include_skips: bool = False) -> str:
        with state_lock:
            parts = [f"workers={active_workers}/{max_workers_cfg}"]
            if failed_conversations > 0:
                parts.append(f"fail={failed_conversations}")
            if include_skips and deduped_sessions > 0:
                parts.append(f"skips={deduped_sessions}")
        return " ".join(parts)

    def _refresh_all_tasks() -> None:
        if ingest_task is not None:
            active_progress.update_stage(ingest_task, meta=_stage_meta(include_skips=True))
        if qa_task is not None:
            active_progress.update_stage(qa_task, meta=_stage_meta(include_skips=False))

    def _on_session_done(
        conv_id: str,
        session_id: str,
        wall_ms: float,
        server_ms: float | None,
        deduped: bool,
    ) -> None:
        nonlocal confirmed_sessions, deduped_sessions
        with state_lock:
            confirmed_sessions += 1
            if deduped:
                deduped_sessions += 1
        logger.log_event(
            "session_ingested",
            {
                "conversation_id": conv_id,
                "session_id": session_id,
                "client_latency_ms": round(wall_ms, 3),
                "server_latency_ms": round(server_ms, 3) if server_ms is not None else None,
                "deduped": deduped,
            },
        )
        logger.debug(
            f"Ingested conversation={conv_id} session={session_id} deduped={deduped} client_ms={wall_ms:.1f}"
        )
        if ingest_task is not None:
            active_progress.update_stage(
                ingest_task,
                advance=1,
                meta=_stage_meta(include_skips=True),
                logger=logger,
            )

    def _on_question_done(
        conv_id: str,
        question_id: str,
        ret_ms: float,
        ctx_tokens: int,
    ) -> None:
        nonlocal completed_questions
        with state_lock:
            completed_questions += 1
        logger.log_event(
            "question_answered",
            {
                "conversation_id": conv_id,
                "question_id": question_id,
                "retrieve_latency_ms": round(ret_ms, 3),
                "context_tokens": ctx_tokens,
            },
        )
        logger.debug(
            f"Answered conversation={conv_id} question={question_id} retrieve_ms={ret_ms:.1f} tokens={ctx_tokens}"
        )
        if qa_task is not None:
            active_progress.update_stage(
                qa_task,
                advance=1,
                meta=_stage_meta(include_skips=False),
                logger=logger,
            )

    def _run_one(idx: int, conv: Conversation) -> _ConversationExecutionResult:
        nonlocal active_workers
        with state_lock:
            active_workers += 1
        _refresh_all_tasks()
        q_count = len(selected_questions[conv.conversation_id])
        logger.log_event(
            "conversation_started",
            {
                "conversation_id": conv.conversation_id,
                "sessions": len(conv.sessions),
                "questions": q_count,
            },
        )
        logger.info(
            f"Conversation started: {conv.conversation_id} (sessions={len(conv.sessions)}, questions={q_count})"
        )
        try:
            return _execute_single_conversation(
                index=idx,
                conversation=conv,
                questions=selected_questions[conv.conversation_id],
                run_id=run_context.run_id,
                provider=provider,
                answer_reader=answer_reader,
                unified_prompt_builder=unified_prompt_builder,
                prediction_transform=prediction_transform,
                skip_ingest=skip_ingest,
                skip_retrieval=skip_retrieval,
                isolation_prefix=isolation_prefix,
                logger=logger,
                on_session_done=_on_session_done,
                on_question_done=_on_question_done,
            )
        finally:
            with state_lock:
                active_workers = max(0, active_workers - 1)
            _refresh_all_tasks()

    def _record_completed(res: _ConversationExecutionResult) -> None:
        nonlocal completed_conversations
        conv_results.append(res)
        with state_lock:
            completed_conversations += 1
        # Conversation 完成即由主线程增量写入，防止长实验中断丢失已完成工作
        if pred_writer is not None and prompt_writer is not None:
            for rec in res.prediction_records:
                pred_writer.append(rec)
            for rec in res.answer_prompt_records:
                prompt_writer.append(rec)
        conversation_status[res.conv_id] = res.status_entry
        atomic_write_json(paths.conversation_status_path, conversation_status)
        logger.log_event(
            "conversation_completed",
            {
                "conversation_id": res.conv_id,
                "sessions": len(res.ingest_latencies_ms) if not skip_ingest else 0,
                "questions": len(res.prediction_records),
            },
        )
        logger.info(
            f"Conversation completed: {res.conv_id} (questions={len(res.prediction_records)})"
        )

    def _record_failure(conv_id: str, exc: Exception) -> None:
        nonlocal first_error, failed_conversations
        if first_error is None:
            first_error = exc
        with state_lock:
            failed_conversations += 1
        safe_err = sanitize_log_text(exc)
        conversation_status[conv_id] = {
            "status": "failed",
            "error": safe_err,
        }
        atomic_write_json(paths.conversation_status_path, conversation_status)
        logger.log_event(
            "conversation_failed",
            {"conversation_id": conv_id, "error": safe_err},
            level="ERROR",
        )
        logger.error(f"Conversation failed {conv_id}: {safe_err}", to_console=True)
        _refresh_all_tasks()

    loop_finished_normally = False
    progress_ctx = active_progress if owned_progress else nullcontext(active_progress)
    if has_on_retry:
        setattr(provider, "on_retry", _http_retry_callback)
    try:
        with progress_ctx:
            if not skip_ingest:
                if is_streaming:
                    ingest_desc = f"{bench_label} · Ingest (streaming)"
                elif active_policy.resume_ingest:
                    ingest_desc = f"{bench_label} · Ingest (resume)"
                else:
                    ingest_desc = f"{bench_label} · Ingest"
                ingest_task = active_progress.begin_stage(
                    ingest_desc,
                    total=total_sessions,
                    meta=f"workers=0/{max_workers_cfg}",
                )
            if not skip_retrieval:
                qa_desc = (
                    f"{bench_label} · Retrieve & Answer (interleaved)"
                    if is_streaming
                    else f"{bench_label} · Retrieve & Answer"
                )
                qa_task = active_progress.begin_stage(
                    qa_desc,
                    total=total_questions,
                    meta=f"workers=0/{max_workers_cfg}",
                )

            try:
                if active_policy.max_workers > 1 and len(indexed_conversations) > 1:
                    with ThreadPoolExecutor(max_workers=active_policy.max_workers) as executor:
                        future_to_conv = {
                            executor.submit(_run_one, idx, conv): conv
                            for idx, conv in indexed_conversations
                        }
                        for future in as_completed(future_to_conv):
                            conv = future_to_conv[future]
                            try:
                                _record_completed(future.result())
                            except Exception as exc:
                                _record_failure(conv.conversation_id, exc)
                else:
                    for idx, conv in indexed_conversations:
                        try:
                            _record_completed(_run_one(idx, conv))
                        except Exception as exc:
                            _record_failure(conv.conversation_id, exc)
                loop_finished_normally = True
            finally:
                # 无论正常结束还是中断，按原始数据集顺序做最终原子重写，保证对外顺序稳定
                conv_results.sort(key=lambda r: r.index)
                prediction_records: list[dict[str, Any]] = []
                answer_prompt_records: list[dict[str, Any]] = []
                session_ingest_latencies_ms: list[float] = []
                server_ingest_latencies_ms: list[float | None] = []
                question_retrieve_latencies_ms: list[float] = []
                server_retrieve_latencies_ms: list[float | None] = []
                question_context_tokens: list[int] = []

                for r in conv_results:
                    prediction_records.extend(r.prediction_records)
                    answer_prompt_records.extend(r.answer_prompt_records)
                    session_ingest_latencies_ms.extend(r.ingest_latencies_ms)
                    server_ingest_latencies_ms.extend(
                        value for value in r.server_ingest_latencies_ms if value is not None
                    )
                    question_retrieve_latencies_ms.extend(r.retrieve_latencies_ms)
                    server_retrieve_latencies_ms.extend(
                        value for value in r.server_retrieve_latencies_ms if value is not None
                    )
                    question_context_tokens.extend(r.context_tokens)

                atomic_write_jsonl(paths.method_predictions_path, prediction_records)
                atomic_write_jsonl(paths.answer_prompts_path, answer_prompt_records)
                atomic_write_json(paths.conversation_status_path, conversation_status)

                if not loop_finished_normally:
                    final_status = "interrupted"
                elif completed_conversations == 0 and failed_conversations > 0:
                    final_status = "failed"
                elif failed_conversations > 0:
                    final_status = "completed_with_failures"
                else:
                    final_status = "completed"

                finished_at = datetime.now(timezone.utc).isoformat()
                stages = dict(manifest.get("stages") or {})
                prior_ingest_stage = dict(((prior_manifest or {}).get("stages") or {}).get("ingest") or {})
                prev_resume_count = int(prior_ingest_stage.get("resume_count") or 0)
                resume_count = prev_resume_count + (1 if active_policy.resume_ingest else 0)
                was_resumed = bool(active_policy.resume_ingest or prior_ingest_stage.get("resumed"))
                if not skip_ingest:
                    ingest_note = (
                        "Resumed static ingest replayed all sessions in order; timings include server idempotent skips and do not reflect fresh cold-start ingestion speed."
                        if was_resumed
                        else "Local manifest records client-observed ingest completion; remote Memory Server state cannot be verified directly."
                    )
                    ingest_entry: dict[str, Any] = {
                        "status": "completed" if final_status == "completed" else final_status,
                        "completed_at": finished_at,
                        "completed_conversations": completed_conversations,
                        "failed_conversations": failed_conversations,
                        "dataset_sha256": dataset_sha256,
                        "question_set_sha256": question_set_sha256,
                        "note": ingest_note,
                    }
                    if was_resumed:
                        ingest_entry["resumed"] = True
                        ingest_entry["resume_count"] = resume_count
                    stages["ingest"] = ingest_entry
                if not skip_retrieval:
                    stage_key = "query" if skip_ingest else "answer"
                    stages[stage_key] = {
                        "status": final_status,
                        "completed_at": finished_at,
                        "completed_conversations": completed_conversations,
                        "failed_conversations": failed_conversations,
                        "completed_questions": len(prediction_records),
                        "answer_model": (protocol_snapshot or {}).get("answer_llm", {}).get("model")
                        or (manifest_extra or {}).get("answer_model")
                        or run_context.model_name,
                        "answer_prompt_sha256": (protocol_snapshot or {}).get("answer_prompt_sha256"),
                        "answer_llm": (protocol_snapshot or {}).get("answer_llm"),
                    }
                manifest["status"] = final_status
                manifest["finished_at"] = finished_at
                manifest["completed_conversations"] = completed_conversations
                manifest["failed_conversations"] = failed_conversations
                manifest["completed_questions"] = len(prediction_records)
                manifest["prediction_file_sha256"] = file_sha256(paths.method_predictions_path)
                manifest["stages"] = stages
                atomic_write_json(paths.manifest_path, manifest)

                remaining_sessions = max(0, total_sessions - confirmed_sessions)
                remaining_questions = max(0, total_questions - completed_questions)
                if ingest_task is not None:
                    ing_parts: list[str] = []
                    if deduped_sessions > 0:
                        ing_parts.append(f"skips={deduped_sessions}")
                    if remaining_sessions > 0:
                        ing_parts.append(f"remaining={remaining_sessions}")
                    if failed_conversations > 0:
                        ing_parts.append(f"fail_convs={failed_conversations}")
                    active_progress.finish_stage(
                        ingest_task,
                        status=final_status,
                        meta=" ".join(ing_parts),
                        remove=remove_progress_on_finish,
                        logger=logger,
                    )
                if qa_task is not None:
                    qa_parts: list[str] = []
                    if remaining_questions > 0:
                        qa_parts.append(f"remaining={remaining_questions}")
                    if failed_conversations > 0:
                        qa_parts.append(f"fail_convs={failed_conversations}")
                    active_progress.finish_stage(
                        qa_task,
                        status=final_status,
                        meta=" ".join(qa_parts),
                        remove=remove_progress_on_finish,
                        logger=logger,
                    )

                logger.log_event(
                    "run_completed",
                    {
                        "run_id": run_context.run_id,
                        "status": final_status,
                        "completed_conversations": completed_conversations,
                        "failed_conversations": failed_conversations,
                        "confirmed_sessions": confirmed_sessions,
                        "deduped_sessions": deduped_sessions,
                        "completed_questions": completed_questions,
                    },
                    level="ERROR" if final_status in {"failed", "interrupted"} else (
                        "WARNING" if final_status == "completed_with_failures" else "INFO"
                    ),
                )
                logger.info(
                    f"Prediction stage finished: status={final_status} convs={completed_conversations}/{len(selected_conversations)} "
                    f"sessions={confirmed_sessions}/{total_sessions} questions={completed_questions}/{total_questions} failed={failed_conversations}",
                    to_console=False,
                )
    finally:
        if has_on_retry:
            setattr(provider, "on_retry", prev_on_retry)
        logger.attach_progress(None)

    if completed_conversations == 0 and failed_conversations > 0:
        if first_error is not None:
            raise first_error
        raise RuntimeError(
            f"All {failed_conversations} conversations failed in run '{run_context.run_id}'. Check logs/events.jsonl for details."
        )

    efficiency_metrics = _efficiency_metrics(
        client_ingest_ms=session_ingest_latencies_ms,
        server_ingest_ms=server_ingest_latencies_ms,
        client_retrieve_ms=question_retrieve_latencies_ms,
        server_retrieve_ms=server_retrieve_latencies_ms,
        context_tokens=question_context_tokens,
    )

    summary_meta: dict[str, Any] = {}
    if active_policy.resume_ingest or bool(
        (((prior_manifest or {}).get("stages") or {}).get("ingest") or {}).get("resumed")
    ):
        prior_ingest = dict(((prior_manifest or {}).get("stages") or {}).get("ingest") or {})
        summary_meta = {
            "resumed": True,
            "resume_count": int(prior_ingest.get("resume_count") or 0) + (1 if active_policy.resume_ingest else 0),
            "ingest_latency_note": "Includes idempotent replay skip responses; do not treat as cold-start ingest throughput.",
        }

    total_questions = sum(len(qs) for qs in selected_questions.values())
    summary = PredictionRunSummary(
        run_id=run_context.run_id,
        dataset_name=dataset.dataset_name,
        total_conversations=len(selected_conversations),
        completed_conversations=completed_conversations,
        total_questions=total_questions,
        completed_questions=len(prediction_records),
        prediction_path=str(paths.method_predictions_path),
        private_label_path=str(paths.evaluator_private_labels_path),
        summary_path=str(paths.summary_path),
        efficiency_metrics=efficiency_metrics,
        metadata=summary_meta,
        failed_conversations=failed_conversations,
    )
    atomic_write_json(paths.summary_path, summary.to_dict())
    return summary


def _build_manifest(
    *,
    run_context: RunContext,
    dataset: Dataset,
    benchmark_variant: str,
    policy: PredictionRunPolicy,
    dataset_sha256: str,
    question_set_sha256: str,
    expected_conversations: int,
    expected_questions: int,
    is_streaming: bool,
    is_smoke: bool,
    is_mock: bool,
    run_mode: str,
    manifest_extra: dict[str, Any] | None,
    protocol_snapshot: dict[str, Any] | None,
    shared_baseline: dict[str, Any] | None,
    memory_server_meta: dict[str, Any] | None,
    provider: MemoryProvider,
    prior_manifest: dict[str, Any] | None,
) -> dict[str, Any]:
    extra = dict(manifest_extra or {})
    provider_method = getattr(provider, "method_name", None) or run_context.method_name
    declared_server = dict(memory_server_meta or {})
    raw_method = declared_server.get("declared_method")
    raw_version = declared_server.get("declared_version")
    server_info = {
        "provider_method": provider_method,
        "declared_method": str(
            raw_method
            if raw_method is not None and str(raw_method).strip()
            else (extra.get("declared_server_method") or "undeclared")
        ),
        "declared_version": str(
            raw_version
            if raw_version is not None and str(raw_version).strip()
            else (extra.get("declared_server_version") or "undeclared")
        ),
        "note": "Black-box Memory Server identity is caller-declared and cannot be independently verified.",
    }
    prior_stages = dict((prior_manifest or {}).get("stages") or {})
    manifest: dict[str, Any] = {
        "run_id": run_context.run_id,
        "run_mode": run_mode,
        "status": "running",
        "benchmark_name": dataset.dataset_name,
        "benchmark_variant": benchmark_variant,
        "streaming": is_streaming,
        "method_name": run_context.method_name,
        "model_name": run_context.model_name,
        "started_at": (prior_manifest or {}).get("started_at") or run_context.started_at,
        "max_workers": policy.max_workers,
        "dataset_was_truncated": policy.dataset_was_truncated,
        "isolation_prefix": policy.isolation_prefix,
        "is_smoke": is_smoke,
        "is_mock": is_mock,
        "expected_conversations": expected_conversations,
        "expected_questions": expected_questions,
        "dataset_sha256": dataset_sha256,
        "question_set_sha256": question_set_sha256,
        "data_identity": {
            "source_path": dataset.metadata.get("source_path") or dataset.metadata.get("source_dir"),
            "split": dataset.metadata.get("split") or dataset.metadata.get("variant") or benchmark_variant,
            "loaded_question_count": dataset.metadata.get("loaded_question_count", expected_questions),
            "mapped_six_capability_question_count": dataset.metadata.get(
                "mapped_six_capability_question_count"
            ),
            "unmapped_question_count": dataset.metadata.get("unmapped_question_count"),
        },
        "memory_server": server_info,
        "shared_protocol": {
            "protocol_version": "1.0",
            "shared_global": shared_baseline or {},
            "benchmark_profile": protocol_snapshot or {},
        },
        "stages": prior_stages,
    }
    if extra:
        manifest.update(extra)
    return manifest


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * fraction
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def _efficiency_metrics(
    *,
    client_ingest_ms: list[float],
    server_ingest_ms: list[float],
    client_retrieve_ms: list[float],
    server_retrieve_ms: list[float],
    context_tokens: list[int],
) -> dict[str, float | None]:
    metrics: dict[str, float | None] = {
        "total_ingest_latency_ms": round(sum(client_ingest_ms), 3),
        "mean_session_ingest_latency_ms": (
            round(_mean(client_ingest_ms), 3) if client_ingest_ms else 0.0
        ),
        "mean_server_ingest_latency_ms": (
            round(_mean(server_ingest_ms), 3) if server_ingest_ms else None
        ),
        "mean_retrieve_latency_ms": (
            round(_mean(client_retrieve_ms), 3) if client_retrieve_ms else 0.0
        ),
        "p50_retrieve_latency_ms": (
            round(_percentile(client_retrieve_ms, 0.50), 3) if client_retrieve_ms else None
        ),
        "p95_retrieve_latency_ms": (
            round(_percentile(client_retrieve_ms, 0.95), 3) if client_retrieve_ms else None
        ),
        "mean_server_retrieve_latency_ms": (
            round(_mean(server_retrieve_ms), 3) if server_retrieve_ms else None
        ),
        "mean_retrieved_context_tokens": (
            round(_mean([float(value) for value in context_tokens]), 2) if context_tokens else 0.0
        ),
    }
    return metrics


def _retrieve_and_answer_question(
    *,
    question: Question,
    isolation_key: str,
    provider: MemoryProvider,
    answer_reader: FrameworkAnswerReader | None,
    unified_prompt_builder: (
        Callable[[Question, RetrievePayload], AnswerPromptResult] | None
    ),
    prediction_transform: Callable[[AnswerResult], AnswerResult] | None,
) -> tuple[dict[str, Any], dict[str, Any], float, float | None, int, str]:
    """对单个问题执行记忆检索 (`retrieve`)、统计检索耗时与 Context Tokens，并生成回答 (`answer`)。"""

    req = RetrieveRequest(
        isolation_key=isolation_key,
        query=question.text,
        question_time=question.question_time,
    )

    start = time.perf_counter()
    res = provider.retrieve(req)
    wall_ms = (time.perf_counter() - start) * 1000.0
    if not res.is_success or res.data is None:
        raise RuntimeError(
            f"Retrieve failed with code={res.code} for question '{question.question_id}': {res.message}"
        )

    server_latency_ms = res.latency_ms
    payload = res.data
    formatted_memory = payload.formatted_memory
    context_tokens, token_method = count_context_tokens(formatted_memory)

    if unified_prompt_builder is not None:
        prompt_result = unified_prompt_builder(question, payload)
    elif answer_reader is not None:
        prompt_result = answer_reader.build_prompt(question, payload)
    else:
        prompt_result = _default_prompt_from_payload(question, payload)

    if answer_reader is not None:
        try:
            answer = answer_reader.generate_answer(
                question=question,
                retrieval=prompt_result,
            )
        except Exception as exc:
            err_msg = str(exc)
            if "content_filter" in err_msg.lower() or "content management policy" in err_msg.lower():
                answer = AnswerResult(
                    conversation_id=question.conversation_id,
                    question_id=question.question_id,
                    answer="",
                    metadata={"error": err_msg, "filtered": True},
                )
            else:
                raise
    else:
        answer = AnswerResult(
            conversation_id=question.conversation_id,
            question_id=question.question_id,
            answer=formatted_memory,
        )

    if prediction_transform is not None:
        answer = prediction_transform(answer)

    merged_metadata = dict(answer.metadata)
    merged_metadata.update(
        {
            "retrieve_latency_ms": round(wall_ms, 3),
            "client_retrieve_latency_ms": round(wall_ms, 3),
            "server_retrieve_latency_ms": (
                round(server_latency_ms, 3) if server_latency_ms is not None else None
            ),
            "retrieved_context_tokens": context_tokens,
            "retrieved_context_token_method": token_method,
        }
    )

    prediction_record = {
        "question_id": question.question_id,
        "conversation_id": question.conversation_id,
        "answer": answer.answer,
        "metadata": merged_metadata,
    }
    prompt_record = {
        "question_id": question.question_id,
        "conversation_id": question.conversation_id,
        "formatted_memory": formatted_memory,
        "retrieved_context_tokens": context_tokens,
        "retrieved_context_token_method": token_method,
        "retrieve_latency_ms": round(wall_ms, 3),
        "client_retrieve_latency_ms": round(wall_ms, 3),
        "server_retrieve_latency_ms": (
            round(server_latency_ms, 3) if server_latency_ms is not None else None
        ),
        "answer_prompt": prompt_result.answer_prompt,
    }
    return (
        prediction_record,
        prompt_record,
        wall_ms,
        server_latency_ms,
        context_tokens,
        token_method,
    )


def _default_prompt_from_payload(
    question: Question, payload: RetrievePayload
) -> AnswerPromptResult:
    memory_context = payload.formatted_memory
    prompt_text = (
        f"Memory Context:\n{memory_context}\n\n"
        f"Question: {question.text}\nAnswer:"
    )
    return AnswerPromptResult(
        conversation_id=question.conversation_id,
        question_id=question.question_id,
        answer_prompt=prompt_text,
        prompt_messages=[PromptMessage(role="user", content=prompt_text)],
    )


def _select_conversations(
    dataset: Dataset, policy: PredictionRunPolicy
) -> list[Conversation]:
    if policy.conversation_ids is None:
        conversations = list(dataset.conversations)
    else:
        by_id = {c.conversation_id: c for c in dataset.conversations}
        missing = [cid for cid in policy.conversation_ids if cid not in by_id]
        if missing:
            raise ConfigurationError(
                f"Unknown conversation_ids in prediction policy: {', '.join(missing)}"
            )
        conversations = [by_id[cid] for cid in policy.conversation_ids]

    if policy.max_new_conversations is not None:
        conversations = conversations[: policy.max_new_conversations]
    return conversations


def _select_questions(
    conversations: list[Conversation], policy: PredictionRunPolicy
) -> dict[str, list[Question]]:
    limit = policy.question_limit_per_conversation
    return {
        conv.conversation_id: list(
            conv.questions[:limit] if limit is not None else conv.questions
        )
        for conv in conversations
    }


def _write_question_artifacts(
    *,
    paths: ExperimentPaths,
    conversations: list[Conversation],
    selected_questions: dict[str, list[Question]],
) -> None:
    """将公开问题与私有标准答案分流写入两个独立的 JSONL Artifact（严防数据泄漏）。"""

    public_rows: list[dict[str, Any]] = []
    private_rows: list[dict[str, Any]] = []
    for conv in conversations:
        conv_id = conv.conversation_id
        for question in selected_questions[conv_id]:
            qid = question.question_id
            if qid not in conv.gold_answers:
                raise ConfigurationError(
                    f"Missing gold answer for question '{qid}' in conversation '{conv_id}'"
                )
            gold = conv.gold_answers[qid]
            public_rows.append(
                {
                    "question_id": qid,
                    "conversation_id": conv_id,
                    "question_text": question.text,
                    "question_time": question.question_time,
                    "category": question.category,
                    "capability": (
                        question.capability.value
                        if hasattr(question.capability, "value")
                        else question.capability
                    ),
                    "options": question.options,
                    "after_session_id": question.after_session_id,
                    "metadata": dict(question.metadata),
                }
            )
            private_rows.append(
                {
                    "question_id": qid,
                    "conversation_id": conv_id,
                    "gold_answer": gold.answer,
                    "metadata": dict(gold.metadata),
                }
            )
    atomic_write_jsonl(paths.public_questions_path, public_rows)
    atomic_write_jsonl(paths.evaluator_private_labels_path, private_rows)


def run_offline_answer(
    run_dir: str | Path,
    answer_reader: FrameworkAnswerReader,
    *,
    expected_benchmark: str | None = None,
    max_workers: int = 1,
    answer_protocol_snapshot: dict[str, Any] | None = None,
    progress: ExperimentProgress | None = None,
    remove_progress_on_finish: bool = False,
) -> PredictionRunSummary:
    """复用已保存的 `formatted_memory` 离线重跑 Answer LLM，不访问 Memory Server。"""
    if max_workers < 1:
        raise ConfigurationError("max_workers must be at least 1")

    paths = ExperimentPaths.create(run_dir)
    if not paths.manifest_path.is_file():
        raise ConfigurationError(f"manifest.json is missing: {paths.manifest_path}")
    manifest = json.loads(paths.manifest_path.read_text(encoding="utf-8"))
    benchmark_name = str(manifest.get("benchmark_name") or "").strip()
    if expected_benchmark is not None and benchmark_name != expected_benchmark:
        raise ConfigurationError(
            f"artifact benchmark mismatch: expected {expected_benchmark}, got {benchmark_name}"
        )

    if not paths.public_questions_path.is_file():
        raise ConfigurationError(f"public_questions is missing: {paths.public_questions_path}")
    if not paths.answer_prompts_path.is_file():
        raise ConfigurationError(
            f"answer_prompts.prediction.jsonl is missing: {paths.answer_prompts_path}"
        )

    public_rows = read_jsonl(paths.public_questions_path)
    prompt_rows = read_jsonl(paths.answer_prompts_path)
    if not prompt_rows:
        raise ConfigurationError(
            f"No saved retrieval contexts in {paths.answer_prompts_path}; run query or full run first."
        )

    public_by_id = {str(row["question_id"]): row for row in public_rows}
    prompt_by_id = {str(row["question_id"]): row for row in prompt_rows}

    work_items: list[tuple[int, Question, dict[str, Any]]] = []
    for idx, pub in enumerate(public_rows):
        qid = str(pub["question_id"])
        if qid not in prompt_by_id:
            continue
        q = Question(
            question_id=qid,
            conversation_id=str(pub["conversation_id"]),
            text=str(pub["question_text"]),
            question_time=pub.get("question_time"),
            category=pub.get("category"),
            capability=pub.get("capability"),
            options=dict(pub.get("options") or {}),
            after_session_id=pub.get("after_session_id"),
            metadata=dict(pub.get("metadata") or {}),
        )
        work_items.append((idx, q, prompt_by_id[qid]))

    def _answer_one(item: tuple[int, Question, dict[str, Any]]) -> tuple[int, dict[str, Any], dict[str, Any]]:
        idx, question, saved_prompt = item
        formatted_memory = str(saved_prompt.get("formatted_memory", ""))
        payload = RetrievePayload(formatted_memory=formatted_memory)
        prompt_result = answer_reader.build_prompt(question, payload)
        answer = answer_reader.generate_answer(question=question, retrieval=prompt_result)

        client_ret_ms = saved_prompt.get("client_retrieve_latency_ms", saved_prompt.get("retrieve_latency_ms"))
        server_ret_ms = saved_prompt.get("server_retrieve_latency_ms")
        ctx_tokens = saved_prompt.get("retrieved_context_tokens")
        token_method = saved_prompt.get("retrieved_context_token_method")
        if ctx_tokens is None:
            ctx_tokens, token_method = count_context_tokens(formatted_memory)

        merged_metadata = dict(answer.metadata)
        merged_metadata.update(
            {
                "retrieve_latency_ms": client_ret_ms,
                "client_retrieve_latency_ms": client_ret_ms,
                "server_retrieve_latency_ms": server_ret_ms,
                "retrieved_context_tokens": ctx_tokens,
                "retrieved_context_token_method": token_method,
            }
        )
        pred_record = {
            "question_id": question.question_id,
            "conversation_id": question.conversation_id,
            "answer": answer.answer,
            "metadata": merged_metadata,
        }
        updated_prompt = dict(saved_prompt)
        updated_prompt["answer_prompt"] = prompt_result.answer_prompt
        return idx, pred_record, updated_prompt

    logger = RunLogger(paths.logs_dir)
    owned_progress = progress is None
    active_progress = ExperimentProgress() if owned_progress else progress
    logger.attach_progress(active_progress)
    total_work = len(work_items)
    state_lock = threading.Lock()
    active_workers = 0
    completed_count = 0

    def _answer_meta() -> str:
        with state_lock:
            return f"workers={active_workers}/{max_workers}"

    logger.log_event(
        "offline_answer_started",
        {
            "run_id": str(manifest.get("run_id") or paths.run_dir.name),
            "benchmark_name": benchmark_name,
            "questions": total_work,
            "max_workers": max_workers,
            "answer_model": answer_reader.client.model_name,
        },
    )
    logger.info(
        f"Offline answer started: benchmark={benchmark_name} questions={total_work} workers={max_workers} model={answer_reader.client.model_name}",
        to_console=False,
    )

    answered: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    answer_task = None
    finished_normally = False
    progress_ctx = active_progress if owned_progress else nullcontext(active_progress)
    try:
        with progress_ctx:
            answer_task = active_progress.begin_stage(
                f"{benchmark_name or 'run'} · Offline Answer",
                total=total_work,
                meta=f"workers=0/{max_workers}",
            )

            def _tracked_answer_one(item: tuple[int, Question, dict[str, Any]]) -> tuple[int, dict[str, Any], dict[str, Any]]:
                nonlocal active_workers, completed_count
                with state_lock:
                    active_workers += 1
                active_progress.update_stage(answer_task, meta=_answer_meta())
                try:
                    result_tuple = _answer_one(item)
                finally:
                    with state_lock:
                        active_workers = max(0, active_workers - 1)
                with state_lock:
                    completed_count += 1
                question = item[1]
                logger.log_event(
                    "question_answered",
                    {
                        "conversation_id": question.conversation_id,
                        "question_id": question.question_id,
                        "offline": True,
                    },
                )
                active_progress.update_stage(
                    answer_task,
                    advance=1,
                    meta=_answer_meta(),
                    logger=logger,
                )
                return result_tuple

            if max_workers > 1 and len(work_items) > 1:
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = [executor.submit(_tracked_answer_one, item) for item in work_items]
                    for fut in as_completed(futures):
                        answered.append(fut.result())
            else:
                for item in work_items:
                    answered.append(_tracked_answer_one(item))
            finished_normally = True
    except Exception as exc:
        safe_err = sanitize_log_text(exc)
        logger.log_event("offline_answer_failed", {"error": safe_err}, level="ERROR")
        logger.error(f"Offline answer failed: {safe_err}", to_console=True)
        raise
    finally:
        if answer_task is not None:
            remaining = max(0, total_work - completed_count)
            finish_meta = f"remaining={remaining}" if remaining > 0 else ""
            active_progress.finish_stage(
                answer_task,
                status="completed" if finished_normally else "interrupted",
                meta=finish_meta,
                remove=remove_progress_on_finish,
                logger=logger,
            )
        logger.attach_progress(None)

    answered.sort(key=lambda item: item[0])
    logger.log_event(
        "offline_answer_completed",
        {"questions": len(answered), "answer_model": answer_reader.client.model_name},
    )
    logger.info(
        f"Offline answer completed: questions={len(answered)}/{total_work} model={answer_reader.client.model_name}",
        to_console=False,
    )
    new_preds = [item[1] for item in answered]
    new_prompts = [item[2] for item in answered]

    atomic_write_jsonl(paths.method_predictions_path, new_preds)
    atomic_write_jsonl(paths.answer_prompts_path, new_prompts)

    existing_summary: dict[str, Any] = {}
    if paths.summary_path.is_file():
        existing_summary = json.loads(paths.summary_path.read_text(encoding="utf-8"))

    efficiency_metrics = dict(existing_summary.get("efficiency_metrics") or {})
    total_conversations = int(
        existing_summary.get("total_conversations")
        or manifest.get("expected_conversations")
        or len({row["conversation_id"] for row in public_rows})
    )
    completed_conversations = len({row["conversation_id"] for row in new_preds})

    updated_at = datetime.now(timezone.utc).isoformat()
    pred_sha256 = file_sha256(paths.method_predictions_path)
    stages = dict(manifest.get("stages") or {})
    stages["answer"] = {
        "status": "completed",
        "completed_at": updated_at,
        "offline": True,
        "completed_questions": len(new_preds),
        "answer_model": answer_reader.client.model_name,
        "answer_prompt_sha256": (answer_protocol_snapshot or {}).get("answer_prompt_sha256"),
        "answer_llm": (answer_protocol_snapshot or {}).get("answer_llm"),
    }
    manifest["model_name"] = answer_reader.client.model_name
    manifest["completed_questions"] = len(new_preds)
    manifest["prediction_file_sha256"] = pred_sha256
    manifest["stages"] = stages
    if isinstance(answer_reader.client, FakeAnswerLLMClient):
        manifest["is_mock"] = True
    if answer_protocol_snapshot:
        shared_proto = dict(manifest.get("shared_protocol") or {})
        bench_prof = dict(shared_proto.get("benchmark_profile") or {})
        for k in ("answer_llm", "answer_prompt_sha256"):
            if k in answer_protocol_snapshot:
                bench_prof[k] = answer_protocol_snapshot[k]
        if "prompts" in answer_protocol_snapshot:
            prompts_copy = dict(bench_prof.get("prompts") or {})
            for pk in ("answer_system", "answer_user", "task_answer_prompts"):
                if pk in answer_protocol_snapshot["prompts"]:
                    prompts_copy[pk] = answer_protocol_snapshot["prompts"][pk]
            bench_prof["prompts"] = prompts_copy
        shared_proto["benchmark_profile"] = bench_prof
        manifest["shared_protocol"] = shared_proto
    manifest["answer_model"] = answer_reader.client.model_name
    atomic_write_json(paths.manifest_path, manifest)

    summary = PredictionRunSummary(
        run_id=str(manifest.get("run_id") or paths.run_dir.name),
        dataset_name=benchmark_name,
        total_conversations=total_conversations,
        completed_conversations=completed_conversations,
        total_questions=len(public_by_id),
        completed_questions=len(new_preds),
        prediction_path=str(paths.method_predictions_path),
        private_label_path=str(paths.evaluator_private_labels_path),
        summary_path=str(paths.summary_path),
        efficiency_metrics=efficiency_metrics,
        failed_conversations=max(0, total_conversations - completed_conversations),
    )
    atomic_write_json(paths.summary_path, summary.to_dict())
    return summary


__all__ = [
    "PredictionRunPolicy",
    "PredictionRunSummary",
    "compute_dataset_sha256",
    "compute_question_set_sha256",
    "compute_question_set_sha256_from_public_records",
    "count_context_tokens",
    "default_isolation_key",
    "run_offline_answer",
    "run_predictions",
]
