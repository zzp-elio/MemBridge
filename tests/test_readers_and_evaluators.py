"""Answer Reader 上下文超限护栏与 Evaluators（ExactMatch / F1 / 双模式 LLMJudge）测试。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from memory_benchmark.core import (
    AnswerResult,
    ContextLengthExceededError,
    GoldAnswerInfo,
    LLMProperties,
    PromptProperties,
    Question,
    RetrievePayload,
    UnifiedCapability,
    load_app_config,
)
from memory_benchmark.evaluators import (
    BinaryJudgeEvaluation,
    LLMJudgeEvaluator,
    RubricJudgeEvaluation,
    compute_event_ordering_metrics,
    create_evaluator,
    parse_judge_response,
)
from memory_benchmark.readers import (
    FakeAnswerLLMClient,
    FrameworkAnswerReader,
    OpenAICompatibleAnswerLLMClient,
)

pytestmark = pytest.mark.unit


def test_exact_match_accepts_only_whole_choice_tokens() -> None:
    evaluator = create_evaluator("exact_match")
    question = Question(question_id="mc", conversation_id="c", text="Which?")

    def score(prediction: str, gold_letter: str) -> float:
        gold = GoldAnswerInfo(question_id="mc", answer=gold_letter, metadata={"ground_truth": gold_letter})
        return evaluator.evaluate(
            question,
            AnswerResult(question_id="mc", conversation_id="c", answer=prediction),
            gold,
        ).score

    assert score("A", "A") == 1.0
    assert score("(A)", "A") == 1.0
    assert score("[B]", "B") == 1.0
    assert score("c", "C") == 1.0
    assert score("A.", "A") == 1.0
    assert score("Apple", "A") == 0.0
    assert score("Answer: B", "B") == 0.0
    assert score("A is probably correct", "A") == 0.0
    assert score("", "A") == 0.0
    assert score("E", "A") == 0.0


def test_dual_schema_llm_judge_pydantic_undecidable_and_error_handling() -> None:
    with pytest.raises(ValidationError):
        BinaryJudgeEvaluation(reason="   ", verdict="CORRECT")
    with pytest.raises(ValidationError):
        BinaryJudgeEvaluation(reason="Partially correct", verdict="PARTIAL")  # type: ignore[arg-type]

    assert RubricJudgeEvaluation(reason="Got 1 out of 2", verdict="PARTIAL").verdict == "PARTIAL"
    assert parse_judge_response('{"reason": "ok", "verdict": "CORRECT"}', mode="binary").score == 1.0
    assert parse_judge_response('{"reason": "no", "verdict": "WRONG"}', mode="binary").score == 0.0
    assert parse_judge_response('{"reason": "partial", "verdict": "PARTIAL"}', mode="rubric").score == 0.5

    # UNDECIDABLE 路由到人工复核；调用异常记为 JUDGE_ERROR 而不二次崩溃
    undec_eval = create_evaluator(
        "llm_judge",
        completion_fn=lambda **_: '{"verdict": "UNDECIDABLE", "reason": "Missing year anchor"}',
    )
    res_u = undec_eval.evaluate(
        Question(question_id="q", conversation_id="c", text="When?"),
        AnswerResult(conversation_id="c", question_id="q", answer="2020"),
        GoldAnswerInfo(question_id="q", answer="2021"),
    )
    assert res_u.details["verdict"] == "UNDECIDABLE"
    assert res_u.details["needs_human_review"] is True

    boom_eval = LLMJudgeEvaluator(completion_fn=lambda **_: (_ for _ in ()).throw(RuntimeError("api down")))
    res_err = boom_eval.evaluate(
        Question(question_id="q", conversation_id="c", text="Color?"),
        AnswerResult(conversation_id="c", question_id="q", answer="blue"),
        GoldAnswerInfo(question_id="q", answer="blue"),
    )
    assert res_err.details["verdict"] == "JUDGE_ERROR"
    assert res_err.details["error_message"] == "api down"
    assert res_err.is_correct is None


def test_benchmark_prompt_branches_options_rubric_and_key_memory_points() -> None:
    cfg = load_app_config(".")

    # 1. BEAM: 逐条 rubric 评估模式 (0/0.5/1.0 均值) + event_ordering 独立指标
    beam_prof = cfg.profile("beam")
    captured_beam: list[tuple[str, str]] = []
    beam_judge = create_evaluator(
        "llm_judge",
        benchmark_name="beam",
        llm_props=beam_prof.judge_llm,
        prompt_props=beam_prof.prompts,
        completion_fn=lambda *, system_prompt, user_prompt: (
            captured_beam.append((system_prompt, user_prompt))
            or '{"score": 0.5, "reason": "Covers part of event"}'
        ),
        equivalence_fn=lambda *, system_prompt, user_prompt: "YES" if "Includes A" in user_prompt else "NO",
    )
    assert getattr(beam_judge, "mode") == "rubric"
    assert getattr(beam_judge, "per_rubric") is True
    assert getattr(beam_judge, "compute_event_ordering") is True
    beam_res = beam_judge.evaluate(
        Question(question_id="b1", conversation_id="bc1", text="Order?", category="event_ordering", capability=UnifiedCapability.TEMPORAL),
        AnswerResult(conversation_id="bc1", question_id="b1", answer="Includes A\nExtra item"),
        GoldAnswerInfo(question_id="b1", answer="Includes A\nIncludes B", metadata={"rubric": ["Includes A", "Includes B"]}),
    )
    assert beam_res.score == 0.5
    assert len(captured_beam) == 2
    assert "[Rubric Criterion]: Includes A" in captured_beam[0][1]
    assert "[Rubric Criterion]: Includes B" not in captured_beam[0][1]
    assert "[Rubric Criterion]: Includes B" in captured_beam[1][1]
    assert "[Rubric Criterion]: Includes A" not in captured_beam[1][1]
    assert beam_res.details["rubric_count"] == 2
    assert len(beam_res.details["rubric_results"]) == 2
    assert beam_res.details["event_ordering_metrics"]["f1"] == pytest.approx(0.5)

    # 2. LongMemEval: 4 个 task_judge_prompts 路由（含 abstention 覆盖）+ Answer Current Date
    lme_prof = cfg.profile("longmemeval")
    for cat, cap, keyword in (
        ("temporal-reasoning", UnifiedCapability.TEMPORAL, "off-by-one"),
        ("knowledge-update", UnifiedCapability.MEMORY_UPDATE, "updated answer"),
        ("single-session-preference", UnifiedCapability.PREFERENCE, "personal information"),
        ("single-session-user", UnifiedCapability.ABSTENTION, "unanswerable"),
    ):
        captured_sys: list[str] = []
        ev = create_evaluator(
            "llm_judge",
            benchmark_name="longmemeval",
            completion_fn=lambda system_prompt, user_prompt, cs=captured_sys: cs.append(system_prompt) or '{"reason": "ok", "verdict": "CORRECT"}',
        )
        ev.evaluate(
            Question(question_id="q", conversation_id="c", text="?", category=cat, capability=cap, question_time="2023-05-01"),
            AnswerResult(conversation_id="c", question_id="q", answer="ans"),
            GoldAnswerInfo(question_id="q", answer="gold"),
        )
        assert any(keyword in p for p in captured_sys)

    lme_reader = FrameworkAnswerReader(client=FakeAnswerLLMClient("ok"), prompts=lme_prof.prompts)
    lme_prompt = lme_reader.build_prompt(
        Question(question_id="l1", conversation_id="c1", text="What?", question_time="2023-05-01"),
        RetrievePayload(formatted_memory="Has a bike."),
    )
    assert "Current Date: 2023-05-01" in lme_prompt.answer_prompt

    # 3. HaluMem: key_memory_points 注入
    captured_halu: list[str] = []
    halu_judge = create_evaluator(
        "llm_judge",
        benchmark_name="halumem",
        completion_fn=lambda *, system_prompt, user_prompt: captured_halu.append(user_prompt) or '{"reason": "ok", "verdict": "CORRECT"}',
    )
    halu_judge.evaluate(
        Question(question_id="h1", conversation_id="hc1", text="Tea?", category="Basic Fact Checking"),
        AnswerResult(conversation_id="hc1", question_id="h1", answer="Oolong"),
        GoldAnswerInfo(question_id="h1", answer="Oolong tea", metadata={"key_memory_points": "User drinks Oolong tea."}),
    )
    assert "User drinks Oolong tea." in captured_halu[0]

    # 4. MemBench: options_text 传递 + ExactMatch
    mem_prof = cfg.profile("membench")
    mem_reader = FrameworkAnswerReader(client=FakeAnswerLLMClient("C"), prompts=mem_prof.prompts)
    mem_q = Question(
        question_id="m1",
        conversation_id="mc1",
        text="Favorite drink?",
        question_time="2024-01-01",
        category="simple",
        options={"A": "Water", "B": "Coffee", "C": "Tea", "D": "Juice"},
    )
    mem_built = mem_reader.build_prompt(mem_q, RetrievePayload(formatted_memory="Prefers tea."))
    assert "C. Tea" in mem_built.answer_prompt
    mem_ans = mem_reader.generate_answer(question=mem_q, retrieval=mem_built)
    assert create_evaluator("exact_match").evaluate(
        mem_q, mem_ans, GoldAnswerInfo(question_id="m1", answer="Tea", metadata={"ground_truth": "C"})
    ).score == 1.0


def test_task_answer_prompt_branch_and_context_limit_fails_explicitly() -> None:
    prompts = PromptProperties(
        answer_user="{memory_context}\n{question}",
        task_answer_prompts={"2": "{memory_context}\nTEMPORAL_BRANCH\n{question}"},
    )
    reader = FrameworkAnswerReader(client=FakeAnswerLLMClient("ok"), prompts=prompts)
    assert "TEMPORAL_BRANCH" in reader.build_prompt(
        Question(question_id="q2", conversation_id="c", text="When?", category="2"),
        RetrievePayload(formatted_memory="mem"),
    ).prompt_messages[1].content
    assert "TEMPORAL_BRANCH" not in reader.build_prompt(
        Question(question_id="q1", conversation_id="c", text="What?", category="1"),
        RetrievePayload(formatted_memory="mem"),
    ).prompt_messages[1].content

    class _DummySDK:
        pass

    client = OpenAICompatibleAnswerLLMClient.__new__(OpenAICompatibleAnswerLLMClient)
    client.settings = LLMProperties(api_key="sk-test", max_context_tokens=5)
    client.model_name = "gpt-4o-mini"
    client._client = _DummySDK()

    with pytest.raises(ContextLengthExceededError, match="silent truncation is disabled"):
        client.complete(prompt="word " * 30)


def test_beam_per_rubric_averaging_native_scores_and_non_scorable_escalation() -> None:
    cfg = load_app_config(".")
    beam_prof = cfg.profile("beam")
    rubric = ["Event 1 happened", "Event 2 happened", "Event 3 happened"]
    responses = iter([
        '{"score": 1.0, "reason": "r1 ok"}',
        '{"score": 0.5, "reason": "r2 partial"}',
        '{"reason": "r3 wrong", "verdict": "WRONG"}',
    ])
    ev = create_evaluator(
        "llm_judge",
        benchmark_name="beam",
        llm_props=beam_prof.judge_llm,
        prompt_props=beam_prof.prompts,
        completion_fn=lambda **_: next(responses),
    )
    res = ev.evaluate(
        Question(question_id="b_ie", conversation_id="c1", text="Facts?", category="information_extraction"),
        AnswerResult(conversation_id="c1", question_id="b_ie", answer="Event 1 happened and maybe Event 2."),
        GoldAnswerInfo(question_id="b_ie", answer="all", metadata={"rubric": rubric}),
    )
    assert res.score == pytest.approx(0.5)
    assert res.details["verdict"] == "PARTIAL"
    assert res.is_correct is False
    assert [r["score"] for r in res.details["rubric_results"]] == [1.0, 0.5, 0.0]

    # 局部 rubric 失败或 UNDECIDABLE 时整题必须升级，不能只平均其余子项
    err_responses = iter(['{"score": 1.0, "reason": "ok"}'])

    def _err_fn(**kwargs):
        try:
            return next(err_responses)
        except StopIteration:
            raise RuntimeError("rubric timeout")

    ev_err = create_evaluator(
        "llm_judge",
        benchmark_name="beam",
        llm_props=beam_prof.judge_llm,
        prompt_props=beam_prof.prompts,
        completion_fn=_err_fn,
    )
    res_err = ev_err.evaluate(
        Question(question_id="b_err", conversation_id="c1", text="Q?", category="information_extraction"),
        AnswerResult(conversation_id="c1", question_id="b_err", answer="Event 1 happened"),
        GoldAnswerInfo(question_id="b_err", answer="all", metadata={"rubric": ["Event 1", "Event 2"]}),
    )
    assert res_err.details["verdict"] == "JUDGE_ERROR"
    assert res_err.details["exclude_from_scorable_mean"] is True
    assert res_err.is_correct is None
    assert res_err.score == 0.0

    undec_responses = iter(['{"score": 1.0, "reason": "ok"}', '{"verdict": "UNDECIDABLE", "reason": "unclear"}'])
    ev_undec = create_evaluator(
        "llm_judge",
        benchmark_name="beam",
        llm_props=beam_prof.judge_llm,
        prompt_props=beam_prof.prompts,
        completion_fn=lambda **_: next(undec_responses),
    )
    res_undec = ev_undec.evaluate(
        Question(question_id="b_u", conversation_id="c1", text="Q?", category="information_extraction"),
        AnswerResult(conversation_id="c1", question_id="b_u", answer="Event 1"),
        GoldAnswerInfo(question_id="c1", answer="all", metadata={"rubric": ["Event 1", "Event 2"]}),
    )
    assert res_undec.details["verdict"] == "UNDECIDABLE"
    assert res_undec.details["needs_human_review"] is True
    assert res_undec.details["exclude_from_scorable_mean"] is True
    assert res_undec.score == 0.0


def test_beam_event_ordering_metrics_kendall_tau_and_error_isolation() -> None:
    exact = compute_event_ordering_metrics(
        ["E1", "E2", "E3"],
        "E1\nE2\nE3",
        align_equivalence_fn=lambda a, b: a == b,
    )
    assert exact["precision"] == pytest.approx(1.0)
    assert exact["recall"] == pytest.approx(1.0)
    assert exact["f1"] == pytest.approx(1.0)
    assert exact["tau_norm"] == pytest.approx(1.0)
    assert exact["final_score"] == pytest.approx(1.0)

    reversed_ord = compute_event_ordering_metrics(
        ["E1", "E2", "E3"],
        "E3\nE2\nE1",
        align_equivalence_fn=lambda a, b: a == b,
    )
    assert reversed_ord["f1"] == pytest.approx(1.0)
    assert reversed_ord["tau_norm"] == pytest.approx(0.0)
    assert reversed_ord["final_score"] == pytest.approx(0.0)

    # 额外对齐出错时只记入 event_ordering_metrics.status='error'，不影响 rubric 主分
    beam_judge = create_evaluator(
        "llm_judge",
        benchmark_name="beam",
        completion_fn=lambda **_: '{"score": 1.0, "reason": "matched"}',
        equivalence_fn=lambda **_: (_ for _ in ()).throw(RuntimeError("equiv failure")),
    )
    res = beam_judge.evaluate(
        Question(question_id="b_eo", conversation_id="c1", text="Order?", category="event_ordering"),
        AnswerResult(conversation_id="c1", question_id="b_eo", answer="E1\nE2"),
        GoldAnswerInfo(question_id="b_eo", answer="E1\nE2", metadata={"rubric": ["E1", "E2"]}),
    )
    assert res.score == pytest.approx(1.0)
    assert res.details["verdict"] == "CORRECT"
    assert res.details["event_ordering_metrics"]["status"] == "error"
    assert "equiv failure" in res.details["event_ordering_metrics"]["error_message"]
