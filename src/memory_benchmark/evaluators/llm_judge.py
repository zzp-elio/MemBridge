"""工业级 Pydantic 双模式强类型 LLM-as-a-Judge 评测器 (`LLMJudgeEvaluator`)。

设计亮点：
1. **Pydantic 双模式（Binary / Rubric）强类型契约**：
   - `BinaryJudgeEvaluation`：针对 LoCoMo、LongMemEval、MemBench、HaluMem 等二元基准，物理杜绝 `PARTIAL`，严格在 `CORRECT`/`WRONG`/`UNDECIDABLE` 中裁决；
   - `RubricJudgeEvaluation`：针对 BEAM 等复合基准，放开 `PARTIAL` 选项评定半部分值；
2. **CoT 思维链思考前置（Reasoning-First）**：
   - 规定 `reason` 字段位于 `verdict` 之前，迫使自回归大模型先生成充分比对事实证据，再基于注意力注意力机制下达裁决；
3. **剥离 `score` 生成与确定性映射**：
   - LLM 仅负责语义判定，分值（1.0 / 0.5 / 0.0）100% 由 Python 字典根据 `verdict` 确定性映射，彻底杜绝大模型数字越界或自相矛盾；
4. **API 语法硬约束 + 运行时多层防线安检**：
   - 请求时携带 `response_format={"type": "json_object"}`，接收后利用 Pydantic `model_validate_json` 实行类型与非空安检，辅以正则围栏剥离与启发式降级兜底。
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from openai import OpenAI
from pydantic import BaseModel, Field, field_validator

from memory_benchmark.core import (
    AnswerResult,
    GoldAnswerInfo,
    JudgeOutputError,
    LLMProperties,
    MetricResult,
    PromptProperties,
    Question,
    UnifiedCapability,
    build_prompt_variable_pool,
    format_prompt_template,
)

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)

VALID_VERDICTS = ("CORRECT", "PARTIAL", "WRONG", "UNDECIDABLE")

VERDICT_SCORE_MAP: dict[str, float] = {
    "CORRECT": 1.0,
    "PARTIAL": 0.5,
    "WRONG": 0.0,
    "UNDECIDABLE": 0.0,
    "JUDGE_ERROR": 0.0,
}

_NON_SCORABLE_VERDICTS = frozenset({"UNDECIDABLE", "JUDGE_ERROR"})


def _has_exact_prompt(prompts: dict[str, str], name: str) -> bool:
    """判断题型模板表里是否有与 name 精确对应的键（忽略大小写和连字符）。"""
    target = name.strip().lower().replace("_", "-")
    return any(key.strip().lower().replace("_", "-") == target for key in prompts)


class BinaryJudgeEvaluation(BaseModel):
    """二元裁判契约（针对 LoCoMo、LongMemEval、MemBench、HaluMem 等非黑即白基准）。

    在 Schema 语法层物理杜绝 PARTIAL，模型只能在 CORRECT、WRONG 与 UNDECIDABLE 间做选择题。
    """

    reason: str = Field(
        ...,
        description="Detailed step-by-step reasoning comparing the predicted answer against the gold answer.",
    )
    verdict: Literal["CORRECT", "WRONG", "UNDECIDABLE"] = Field(
        ...,
        description="Final judgment verdict. Must be one of CORRECT, WRONG, or UNDECIDABLE.",
    )

    @field_validator("reason")
    @classmethod
    def validate_reason_not_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reason must not be empty or blank")
        return cleaned


class RubricJudgeEvaluation(BaseModel):
    """三档量规裁判契约（针对 BEAM 等复合多实体或部分正确基准）。

    语法层开放 PARTIAL 选项，允许按 0.5 分评定部分记忆召回。
    """

    reason: str = Field(
        ...,
        description="Detailed step-by-step reasoning comparing the predicted answer against the gold answer.",
    )
    verdict: Literal["CORRECT", "PARTIAL", "WRONG", "UNDECIDABLE"] = Field(
        ...,
        description="Final judgment verdict. Must be one of CORRECT, PARTIAL, WRONG, or UNDECIDABLE.",
    )

    @field_validator("reason")
    @classmethod
    def validate_reason_not_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reason must not be empty or blank")
        return cleaned


@dataclass(frozen=True)
class JudgeDecision:
    """LLM 裁判解析后的结构化裁决结果。"""

    verdict: str
    score: float
    reason: str
    needs_human_review: bool = False
    raw_response: str = ""
    error_message: str | None = None

    @property
    def is_correct(self) -> bool | None:
        if self.verdict in {"UNDECIDABLE", "JUDGE_ERROR"}:
            return None
        return self.verdict == "CORRECT" or self.score >= 1.0


def parse_judge_response(
    text: str,
    mode: Literal["binary", "rubric"] = "binary",
) -> JudgeDecision:
    """解析裁判 LLM 输出，优先使用对应模式的 Pydantic 模型校验，辅以正则与启发式降级。"""
    cleaned = (text or "").strip()
    if not cleaned:
        raise JudgeOutputError("Judge LLM returned an empty response")

    schema_cls: type[BaseModel] = RubricJudgeEvaluation if mode == "rubric" else BinaryJudgeEvaluation

    # 1. 第一防线：使用 Pydantic 强类型反序列化校验
    json_candidate = cleaned
    match = _JSON_BLOCK_RE.search(cleaned)
    if match:
        json_candidate = match.group(0)

    try:
        parsed = schema_cls.model_validate_json(json_candidate)
        verdict = str(parsed.verdict).upper()
        reason = str(parsed.reason).strip()
        score = VERDICT_SCORE_MAP.get(verdict, 0.0)
        needs_review = (verdict == "UNDECIDABLE")
        return JudgeDecision(
            verdict=verdict,
            score=score,
            reason=reason or ("Insufficient context; routed to human review." if needs_review else ""),
            needs_human_review=needs_review,
            raw_response=cleaned,
        )
    except Exception:
        # Pydantic 校验未通过时（如字段命名略有出入或老测试桩），进入第二防线
        pass

    # 2. 第二防线：提取 JSON 字典并进行别名容错
    if match:
        try:
            payload = json.loads(match.group(0))
            if isinstance(payload, dict):
                raw_v = str(payload.get("verdict") or payload.get("label") or "").strip().upper()
                raw_r = str(payload.get("reason") or payload.get("explanation") or "").strip()

                if not raw_v and "score" in payload:
                    raw_score_val = payload.get("score")
                    if isinstance(raw_score_val, (int, float)) and not isinstance(raw_score_val, bool):
                        s_val = float(raw_score_val)
                        if s_val >= 0.999:
                            raw_v = "CORRECT"
                        elif s_val >= 0.499:
                            raw_v = "PARTIAL"
                        elif s_val >= 0.0:
                            raw_v = "WRONG"

                if raw_v in {"CORRECT", "PARTIAL", "WRONG", "UNDECIDABLE"}:
                    if mode == "binary" and raw_v == "PARTIAL":
                        raw_v = "WRONG"
                    needs_review = (raw_v == "UNDECIDABLE")
                    return JudgeDecision(
                        verdict=raw_v,
                        score=VERDICT_SCORE_MAP.get(raw_v, 0.0),
                        reason=raw_r or ("Insufficient context; routed to human review." if needs_review else ""),
                        needs_human_review=needs_review,
                        raw_response=cleaned,
                    )
        except Exception:
            pass

    # 3. 第三防线：首词启发式扫描兜底（保证离线测试桩与极端异常不中断主循环）
    upper = cleaned.upper()
    if "UNDECIDABLE" in upper:
        return JudgeDecision("UNDECIDABLE", 0.0, cleaned, True, cleaned)
    if upper.startswith("CORRECT") or upper.startswith("YES"):
        return JudgeDecision("CORRECT", 1.0, cleaned, False, cleaned)
    if mode == "rubric" and upper.startswith("PARTIAL"):
        return JudgeDecision("PARTIAL", 0.5, cleaned, False, cleaned)
    if upper.startswith("WRONG") or upper.startswith("INCORRECT") or upper.startswith("NO"):
        return JudgeDecision("WRONG", 0.0, cleaned, False, cleaned)

    raise JudgeOutputError(f"Unable to parse Judge LLM response into {schema_cls.__name__}: {cleaned!r}")


_EVENT_EQUIV_SYSTEM_PROMPT = (
    "You are a binary classifier.\n"
    "If the TWO snippets describe the SAME event/fact, reply **YES**\n"
    "Otherwise reply **NO**. No extra words.\n"
    "DO NOT provide any explanation."
)


def _kendall_tau_b(x: list[int], y: list[int]) -> float | None:
    """精确复现 `scipy.stats.kendalltau(..., variant='b')`（无额外三方重依赖）。"""
    n = len(x)
    if n < 2 or len(y) != n:
        return None
    concordant = discordant = ties_x = ties_y = 0
    for i in range(n):
        for j in range(i + 1, n):
            dx = x[i] - x[j]
            dy = y[i] - y[j]
            if dx == 0 and dy == 0:
                ties_x += 1
                ties_y += 1
            elif dx == 0:
                ties_x += 1
            elif dy == 0:
                ties_y += 1
            elif dx * dy > 0:
                concordant += 1
            else:
                discordant += 1
    total_pairs = n * (n - 1) // 2
    denom_x = total_pairs - ties_x
    denom_y = total_pairs - ties_y
    if denom_x <= 0 or denom_y <= 0:
        return None
    return (concordant - discordant) / math.sqrt(denom_x * denom_y)


def compute_event_ordering_metrics(
    reference_list: list[str],
    system_answer: str,
    *,
    align_equivalence_fn: Callable[[str, str], bool],
) -> dict[str, Any]:
    """按 BEAM `compute_metrics.py::event_ordering_score` 计算对齐 Precision/Recall/F1、Kendall tau_norm 与 final_score。"""
    system_lines = [line.strip() for line in str(system_answer).splitlines() if line.strip()]
    if not reference_list or not system_lines:
        return {
            "precision": 0.0,
            "recall": 0.0,
            "f1": 0.0,
            "tau_norm": 0.0,
            "final_score": 0.0,
            "reference_count": len(reference_list),
            "system_count": len(system_lines),
            "matched_count": 0,
            "canonical_system": [],
        }

    used: set[int] = set()
    system_canon: list[str] = []
    for sys_item in system_lines:
        matched_idx: int | None = None
        for idx, ref_item in enumerate(reference_list):
            if idx in used:
                continue
            if align_equivalence_fn(ref_item, sys_item):
                matched_idx = idx
                break
        if matched_idx is not None:
            system_canon.append(reference_list[matched_idx])
            used.add(matched_idx)
        else:
            system_canon.append(sys_item)

    ref_set = set(reference_list)
    sys_set = set(system_canon)
    tp = len(ref_set & sys_set)
    fp = len([item for item in system_canon if item not in ref_set])
    fn = len([item for item in reference_list if item not in sys_set])

    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) else 0.0

    union = list(dict.fromkeys(list(reference_list) + system_canon))
    tie_rank = len(union) + 1

    def _to_rank(seq: list[str]) -> list[int]:
        pos = {item: idx + 1 for idx, item in enumerate(seq)}
        return [pos.get(u, tie_rank) for u in union]

    tau_b = _kendall_tau_b(_to_rank(reference_list), _to_rank(system_canon))
    tau_norm = (tau_b + 1.0) / 2.0 if tau_b is not None else 0.0
    final_score = tau_norm * f1
    return {
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "tau_norm": tau_norm,
        "final_score": final_score,
        "reference_count": len(reference_list),
        "system_count": len(system_lines),
        "matched_count": len(used),
        "canonical_system": system_canon,
    }


@dataclass
class LLMJudgeEvaluator:
    """遵循构造器依赖注入 (DI) 的通用 LLM 裁判评估器（支持 BEAM 逐 rubric 与 event_ordering）。"""

    llm_props: LLMProperties = field(default_factory=LLMProperties)
    prompt_props: PromptProperties = field(default_factory=PromptProperties)
    mode: Literal["binary", "rubric"] = "binary"
    per_rubric: bool = False
    compute_event_ordering: bool = False
    completion_fn: Any | None = None
    equivalence_fn: Any | None = None
    metric_name: str = "llm_judge"
    on_retry: Any | None = field(default=None, repr=False)
    _client: Any = field(default=None, init=False, repr=False)
    _client_lock: Any = field(default_factory=threading.Lock, init=False, repr=False)

    def _get_client(self) -> OpenAI:
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    self._client = OpenAI(
                        api_key=self.llm_props.require_api_key(),
                        base_url=self.llm_props.base_url,
                        timeout=self.llm_props.timeout_seconds,
                        max_retries=self.llm_props.max_retries,
                    )
        return self._client

    def _call_judge_llm(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        json_mode: bool = True,
    ) -> str:
        if not json_mode and callable(self.equivalence_fn):
            return str(self.equivalence_fn(system_prompt=system_prompt, user_prompt=user_prompt))
        if callable(self.completion_fn):
            return str(self.completion_fn(system_prompt=system_prompt, user_prompt=user_prompt))

        client = self._get_client()
        messages: list[dict[str, str]] = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt.strip()})
        messages.append({"role": "user", "content": user_prompt.strip()})

        kwargs: dict[str, Any] = {
            "model": self.llm_props.model,
            "messages": messages,
            "temperature": self.llm_props.temperature,
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        if self.llm_props.max_tokens and self.llm_props.max_tokens > 0:
            kwargs["max_tokens"] = self.llm_props.max_tokens

        max_attempts = 4
        endpoint_kind = "judge_llm_json" if json_mode else "judge_llm_event_equiv"
        for attempt in range(max_attempts):
            try:
                resp = client.chat.completions.create(**kwargs)
                content = resp.choices[0].message.content
                return "" if content is None else str(content)
            except Exception as exc:
                if attempt < max_attempts - 1:
                    sleep_s = min(1.5 ** attempt, 8.0)
                    if callable(self.on_retry):
                        try:
                            self.on_retry(
                                {
                                    "endpoint": endpoint_kind,
                                    "attempt": attempt + 1,
                                    "next_attempt": attempt + 2,
                                    "max_attempts": max_attempts,
                                    "wait_seconds": sleep_s,
                                    "reason": f"{type(exc).__name__}: {exc}",
                                }
                            )
                        except Exception:
                            pass
                    time.sleep(sleep_s)
                else:
                    raise

    def _judge_single_item(
        self,
        *,
        question: Question,
        answer: AnswerResult,
        gold: GoldAnswerInfo,
        system_template: str,
        user_template: str,
        rubric_item: str | None = None,
    ) -> JudgeDecision:
        extra = {**question.metadata, **gold.metadata}
        if rubric_item is not None:
            extra["rubric_item"] = rubric_item
            extra["rubric"] = rubric_item
        variables = build_prompt_variable_pool(
            question_text=question.text,
            question_time=question.question_time or "",
            gold_answer=gold.answer,
            predicted_answer=answer.answer,
            conversation_id=question.conversation_id,
            category=question.category or "",
            options=question.options,
            extra=extra,
        )
        system_prompt = format_prompt_template(system_template, variables).strip()
        user_prompt = format_prompt_template(user_template, variables).strip()
        try:
            raw_output = self._call_judge_llm(system_prompt, user_prompt, json_mode=True)
            return parse_judge_response(raw_output, mode=self.mode)
        except Exception as exc:
            return JudgeDecision(
                verdict="JUDGE_ERROR",
                score=0.0,
                reason=f"Judge invocation failed after retries: {exc}",
                needs_human_review=True,
                raw_response="",
                error_message=str(exc),
            )

    def _check_event_equivalence(self, first_snippet: str, second_snippet: str) -> bool:
        user_prompt = f"First snippet: {first_snippet}\n\nSecond snippet: {second_snippet}"
        raw = self._call_judge_llm(_EVENT_EQUIV_SYSTEM_PROMPT, user_prompt, json_mode=False)
        return "yes" in raw.lower()

    def evaluate(
        self,
        question: Question,
        answer: AnswerResult,
        gold: GoldAnswerInfo,
    ) -> MetricResult:
        """渲染注入的 `prompt_props`，调用 Judge LLM 并解析结构化裁决结果。"""
        route_category = question.category
        if (
            question.unified_capability == UnifiedCapability.ABSTENTION
            and _has_exact_prompt(self.prompt_props.task_judge_prompts, "abstention")
        ):
            route_category = "abstention"
        system_template = self.prompt_props.get_judge_system(route_category)
        user_template = self.prompt_props.judge_user

        raw_rubric = gold.metadata.get("rubric")
        rubric_items = (
            [str(item).strip() for item in raw_rubric if str(item).strip()]
            if isinstance(raw_rubric, list)
            else []
        )

        if self.per_rubric and rubric_items:
            decisions = [
                self._judge_single_item(
                    question=question,
                    answer=answer,
                    gold=gold,
                    system_template=system_template,
                    user_template=user_template,
                    rubric_item=item,
                )
                for item in rubric_items
            ]
            rubric_results = [
                {
                    "rubric_index": idx,
                    "rubric_item": item,
                    "verdict": dec.verdict,
                    "score": dec.score,
                    "reason": dec.reason,
                    "needs_human_review": dec.needs_human_review,
                    "error_message": dec.error_message,
                }
                for idx, (item, dec) in enumerate(zip(rubric_items, decisions))
            ]

            if any(dec.verdict == "JUDGE_ERROR" for dec in decisions):
                q_verdict = "JUDGE_ERROR"
                q_score = 0.0
                q_is_correct: bool | None = None
                q_needs_review = True
                q_reason = "; ".join(
                    f"[{idx}] {dec.error_message or dec.reason}"
                    for idx, dec in enumerate(decisions)
                    if dec.verdict == "JUDGE_ERROR"
                )
            elif any(dec.verdict == "UNDECIDABLE" for dec in decisions):
                q_verdict = "UNDECIDABLE"
                q_score = 0.0
                q_is_correct = None
                q_needs_review = True
                q_reason = "; ".join(
                    f"[{idx}] {dec.reason}"
                    for idx, dec in enumerate(decisions)
                    if dec.verdict == "UNDECIDABLE"
                )
            else:
                q_score = sum(dec.score for dec in decisions) / len(decisions)
                if q_score >= 1.0 - 1e-9:
                    q_verdict = "CORRECT"
                    q_is_correct = True
                elif q_score <= 1e-9:
                    q_verdict = "WRONG"
                    q_is_correct = False
                else:
                    q_verdict = "PARTIAL"
                    q_is_correct = False
                q_needs_review = False
                q_reason = f"Aggregated across {len(decisions)} rubric item(s); mean={q_score:.4f}."

            details: dict[str, Any] = {
                "question_id": question.question_id,
                "conversation_id": question.conversation_id,
                "mode": self.mode,
                "per_rubric": True,
                "rubric_count": len(rubric_items),
                "rubric_results": rubric_results,
                "verdict": q_verdict,
                "reason": q_reason,
                "needs_human_review": q_needs_review,
                "error_message": q_reason if q_verdict == "JUDGE_ERROR" else None,
                "exclude_from_scorable_mean": q_verdict in _NON_SCORABLE_VERDICTS,
                "judge_model": self.llm_props.model,
                "judge_temperature": self.llm_props.temperature,
            }

            if (
                self.compute_event_ordering
                and (question.category or "").strip().lower() == "event_ordering"
            ):
                try:
                    details["event_ordering_metrics"] = compute_event_ordering_metrics(
                        rubric_items,
                        answer.answer,
                        align_equivalence_fn=self._check_event_equivalence,
                    )
                except Exception as exc:
                    details["event_ordering_metrics"] = {
                        "status": "error",
                        "error_message": str(exc),
                    }

            return MetricResult(
                metric_name=self.metric_name,
                score=q_score,
                is_correct=q_is_correct,
                details=details,
            )

        decision = self._judge_single_item(
            question=question,
            answer=answer,
            gold=gold,
            system_template=system_template,
            user_template=user_template,
            rubric_item=gold.answer if self.mode == "rubric" else None,
        )
        return MetricResult(
            metric_name=self.metric_name,
            score=decision.score,
            is_correct=decision.is_correct,
            details={
                "question_id": question.question_id,
                "conversation_id": question.conversation_id,
                "mode": self.mode,
                "per_rubric": self.per_rubric,
                "verdict": decision.verdict,
                "reason": decision.reason,
                "needs_human_review": decision.needs_human_review,
                "error_message": decision.error_message,
                "exclude_from_scorable_mean": decision.verdict in _NON_SCORABLE_VERDICTS,
                "judge_model": self.llm_props.model,
                "judge_temperature": self.llm_props.temperature,
            },
        )


__all__ = [
    "BinaryJudgeEvaluation",
    "JudgeDecision",
    "LLMJudgeEvaluator",
    "RubricJudgeEvaluation",
    "VALID_VERDICTS",
    "VERDICT_SCORE_MAP",
    "compute_event_ordering_metrics",
    "parse_judge_response",
]
