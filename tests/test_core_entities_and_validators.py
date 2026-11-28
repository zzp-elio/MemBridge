"""核心数据实体、公私数据隔离、校验器、6 类能力映射与安全模板注入单元测试。"""

from __future__ import annotations

import re

import pytest

from memory_benchmark.core import (
    AnswerResult,
    Conversation,
    Dataset,
    DatasetValidationError,
    GoldAnswerInfo,
    ImageRef,
    Question,
    Session,
    Turn,
    UnifiedCapability,
    build_prompt_variable_pool,
    format_prompt_template,
    map_native_task_to_capability,
    validate_conversation,
)

pytestmark = pytest.mark.unit


def test_public_private_entity_isolation_contract() -> None:
    """核心实体严格分离公开问题/上下文与私有 standard answer / metadata。"""
    question = Question(
        question_id="q1",
        conversation_id="conv1",
        text="What does Alice like?",
        category="single-hop",
    )
    assert not hasattr(question, "answer")

    image = ImageRef(image_id="img1", path="/tmp/a.jpg", caption="a whiteboard")
    session = Session(
        session_id="s1",
        session_time="2024-01-01",
        turns=[Turn(turn_id="t1", speaker="Alice", content="I like tea.", images=[image])],
        private_metadata={"source_format": "halumem_session"},
    )
    public_session = session.to_dict()
    assert "private_metadata" not in public_session
    assert session.private_metadata["source_format"] == "halumem_session"
    assert session.turns[0].images[0].caption == "a whiteboard"

    conversation = Conversation(
        conversation_id="conv1",
        sessions=[session],
        questions=[question],
        gold_answers={"q1": GoldAnswerInfo(question_id="q1", answer="Alice likes tea.")},
    )
    public_payload = conversation.to_public_dict()
    assert "gold_answers" not in public_payload
    assert "GoldAnswerInfo" not in str(public_payload)
    assert "Alice likes tea." not in str(public_payload)

    result = AnswerResult(question_id="q1", conversation_id="conv1", answer="tea")
    assert not hasattr(result, "gold_answer")

    dataset = Dataset(dataset_name="dummy", conversations=[conversation])
    assert dataset.to_dict()["conversations"][0]["conversation_id"] == "conv1"


def test_validate_conversation_rejects_unknown_or_blank_after_session_id() -> None:
    """流式 `after_session_id` 必须引用前置存在的真实 session，否则校验直接失败。"""
    bad_unknown = Conversation(
        conversation_id="hc-bad",
        sessions=[Session(session_id="s1", turns=[Turn("t1", "user", "hi")])],
        questions=[Question(question_id="q1", conversation_id="hc-bad", text="?", after_session_id="missing")],
        gold_answers={"q1": GoldAnswerInfo("q1", "yes")},
    )
    with pytest.raises(DatasetValidationError, match="missing"):
        validate_conversation(bad_unknown)

    bad_blank = Conversation(
        conversation_id="hc-blank",
        sessions=[Session(session_id="s1", turns=[Turn("t1", "user", "hi")])],
        questions=[Question(question_id="q1", conversation_id="hc-blank", text="?", after_session_id="   ")],
        gold_answers={"q1": GoldAnswerInfo("q1", "yes")},
    )
    with pytest.raises(DatasetValidationError, match="after_session_id"):
        validate_conversation(bad_blank)


def test_unified_6_capabilities_taxonomy_mapping() -> None:
    """验证 6 类记忆评测类型映射以及不支持融合归类的原生题返回 None。"""
    assert len(UnifiedCapability) == 6
    assert UnifiedCapability.FACT_RECALL.label_zh == "事实回忆"
    assert UnifiedCapability.MULTI_HOP.label_zh == "多证据综合"
    assert UnifiedCapability.TEMPORAL.label_zh == "时间与顺序"
    assert UnifiedCapability.MEMORY_UPDATE.label_zh == "记忆更新"
    assert UnifiedCapability.ABSTENTION.label_zh == "拒答"
    assert UnifiedCapability.PREFERENCE.label_zh == "个性化"

    assert map_native_task_to_capability("locomo", "1") == UnifiedCapability.MULTI_HOP
    assert map_native_task_to_capability("locomo", "2") == UnifiedCapability.TEMPORAL
    assert map_native_task_to_capability("locomo", "3") is None
    assert map_native_task_to_capability("locomo", "4") == UnifiedCapability.FACT_RECALL
    assert map_native_task_to_capability("locomo", "5") is None

    assert map_native_task_to_capability("longmemeval", "single_session_user") == UnifiedCapability.FACT_RECALL
    assert map_native_task_to_capability("longmemeval", "multi_session") == UnifiedCapability.MULTI_HOP
    assert map_native_task_to_capability("longmemeval", "temporal_reasoning") == UnifiedCapability.TEMPORAL
    assert map_native_task_to_capability("longmemeval", "dynamic_knowledge_update") == UnifiedCapability.MEMORY_UPDATE
    assert map_native_task_to_capability("longmemeval", "preference_switch") == UnifiedCapability.PREFERENCE
    assert map_native_task_to_capability("longmemeval", "multi_session_abs") == UnifiedCapability.ABSTENTION

    assert map_native_task_to_capability("beam", "information_extraction") == UnifiedCapability.FACT_RECALL
    assert map_native_task_to_capability("beam", "event_ordering") == UnifiedCapability.TEMPORAL
    assert map_native_task_to_capability("beam", "preference_following") == UnifiedCapability.PREFERENCE
    assert map_native_task_to_capability("beam", "contradiction_resolution") is None
    assert map_native_task_to_capability("beam", "instruction_following") is None
    assert map_native_task_to_capability("beam", "summarization") is None

    assert map_native_task_to_capability("membench", "simple") == UnifiedCapability.FACT_RECALL
    assert map_native_task_to_capability("membench", "aggregative") == UnifiedCapability.MULTI_HOP
    assert map_native_task_to_capability("membench", "knowledge_update") == UnifiedCapability.MEMORY_UPDATE
    assert map_native_task_to_capability("membench", "highlevel") is None
    assert map_native_task_to_capability("membench", "post_processing") is None
    assert map_native_task_to_capability("membench", "noisy") is None

    assert map_native_task_to_capability("halumem", "basic_fact") == UnifiedCapability.FACT_RECALL
    assert map_native_task_to_capability("halumem", "memory_conflict") is None
    assert map_native_task_to_capability("halumem", "memory_boundary") == UnifiedCapability.ABSTENTION
    assert map_native_task_to_capability("halumem", "generalization") is None

    q = Question(question_id="q-test", conversation_id="c-test", text="x?", capability="temporal")
    assert q.unified_capability == UnifiedCapability.TEMPORAL


def test_prompt_template_zero_unfilled_variables_and_json_brace_safety() -> None:
    """模板渲染无未赋值变量残留、支持 list 型 rubric 条目，且免疫 JSON 花括号。"""
    raw_template = (
        'Return JSON: {"reason": "ok", "verdict": "CORRECT"}\n'
        "[Context]: {memory_context}\n"
        "[Date]: {date}\n"
        "[Question]: {question}\n"
        "[Rubric]:\n{rubric}\n"
        "[Gold]: {gold_answer}\n"
        "[Prediction]: {predicted_answer}"
    )
    variables = build_prompt_variable_pool(
        question_text="What is the capital?",
        memory_context="France capital is Paris.",
        question_time="2026-05-01",
        gold_answer="Paris",
        predicted_answer="Paris",
        extra={"rubric": ["Mentions Paris", "Concise"]},
    )
    rendered = format_prompt_template(raw_template, variables)
    assert '{"reason": "ok", "verdict": "CORRECT"}' in rendered
    assert "- Mentions Paris\n- Concise" in rendered
    assert re.findall(r"\{[A-Za-z_][A-Za-z0-9_]*\}", rendered) == []
