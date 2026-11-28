"""五大 Benchmark 原生 Adapter 适配、固定冒烟 fixture 与可选真实本地数据验证。"""

from __future__ import annotations

from pathlib import Path

import pytest

from memory_benchmark.benchmark_adapters import (
    get_adapter,
    smoke_fixtures_root,
)
from memory_benchmark.benchmark_adapters.base import BenchmarkAdapter
from memory_benchmark.core import (
    Conversation,
    Dataset,
    GoldAnswerInfo,
    Question,
    Session,
    Turn,
    UnifiedCapability,
    load_suite_config,
)

pytestmark = pytest.mark.integration


class _MixedNativeAdapter(BenchmarkAdapter):
    name = "mixed_native"

    def load_dataset(self, limit: int | None = None) -> Dataset:
        return Dataset(
            dataset_name="locomo",
            conversations=[
                Conversation(
                    conversation_id="c1",
                    sessions=[Session(session_id="s1", turns=[Turn("t1", "user", "hi")])],
                    questions=[
                        Question(
                            question_id="q1",
                            conversation_id="c1",
                            text="cat 4?",
                            category="4",
                            capability=UnifiedCapability.FACT_RECALL,
                        ),
                        Question(
                            question_id="q2",
                            conversation_id="c1",
                            text="cat 3 open domain?",
                            category="3",
                            capability=None,
                        ),
                    ],
                    gold_answers={
                        "q1": GoldAnswerInfo("q1", "a1"),
                        "q2": GoldAnswerInfo("q2", "a2"),
                    },
                )
            ],
        )


def test_native_adapter_retains_unmapped_questions_and_records_counts(tmp_path: Path) -> None:
    dataset = _MixedNativeAdapter(tmp_path).load()
    assert [q.question_id for q in dataset.conversations[0].questions] == ["q1", "q2"]
    assert dataset.metadata["loaded_question_count"] == 2
    assert dataset.metadata["mapped_six_capability_question_count"] == 1
    assert dataset.metadata["unmapped_question_count"] == 1


def test_packaged_smoke_fixtures_load_via_real_adapters_covering_all_branches() -> None:
    """五套固定极小原始格式 smoke fixture 可直接由官方原生 Adapter 加载，共 12 题且覆盖全部协议分支。"""
    smoke_root = smoke_fixtures_root()
    suite = load_suite_config(".")

    counts: dict[str, int] = {}
    datasets = {}
    for bench_name, spec in suite.benchmarks.items():
        ds = get_adapter(bench_name, smoke_root, variant=spec.variant).load()
        datasets[bench_name] = ds
        counts[bench_name] = sum(len(c.questions) for c in ds.conversations)

    assert counts == {"locomo": 2, "longmemeval": 5, "beam": 2, "membench": 1, "halumem": 2}
    assert sum(counts.values()) == 12

    # LoCoMo: 至少 2 个独立对话/隔离空间，其中 1 个含 >= 2 session，保留真实具名 speaker
    locomo = datasets["locomo"]
    assert len(locomo.conversations) == 2
    assert [len(c.sessions) for c in locomo.conversations] == [2, 1]
    speakers = {t.speaker for c in locomo.conversations for s in c.sessions for t in s.turns}
    assert {"Caroline", "Melanie", "Alice", "Bob"} <= speakers

    # LongMemEval: 覆盖 fact、update、temporal、preference、abstention (_abs)
    lme_caps = {q.unified_capability for c in datasets["longmemeval"].conversations for q in c.questions}
    assert lme_caps == {
        UnifiedCapability.FACT_RECALL,
        UnifiedCapability.MEMORY_UPDATE,
        UnifiedCapability.TEMPORAL,
        UnifiedCapability.PREFERENCE,
        UnifiedCapability.ABSTENTION,
    }

    # BEAM: 含 rubric 与 event_ordering，且尾部标记被清理
    beam = datasets["beam"]
    assert [q.category for q in beam.conversations[0].questions] == ["information_extraction", "event_ordering"]
    assert all("rubric" in ga.metadata for ga in beam.conversations[0].gold_answers.values())
    assert "->->" not in beam.conversations[0].sessions[0].turns[0].content

    # MemBench: 选择题含 A/B/C/D options 与 ground_truth
    mem_q = datasets["membench"].conversations[0].questions[0]
    assert set(mem_q.options.keys()) == {"A", "B", "C", "D"}
    assert datasets["membench"].conversations[0].gold_answers[mem_q.question_id].metadata["ground_truth"] == "B"

    # HaluMem: 流式标定、跨 2 个 session 按 after_session_id 交错、且含 key_memory_points
    halu = datasets["halumem"]
    assert halu.metadata["streaming"] is True
    assert [q.after_session_id for q in halu.conversations[0].questions] == ["s1", "s2"]
    assert all(
        ga.metadata.get("key_memory_points")
        for ga in halu.conversations[0].gold_answers.values()
    )


def test_real_benchmarks_load_native_questions() -> None:
    """本地完整 data/ 存在时验证五基准全量/限额原生加载口径（含未映射六类的题）。"""
    root = Path(__file__).resolve().parents[1]
    required = [
        root / "data/locomo/locomo10.json",
        root / "data/longmemeval/longmemeval_s_cleaned.json",
        root / "data/halumem/HaluMem-Medium.jsonl",
        root / "data/BEAM/beam_dataset/100K",
        root / "data/membench/Membenchdata/data2test/0-10k",
    ]
    if not all(path.exists() for path in required):
        pytest.skip("local benchmark data is not present")

    for name, variant, limit in (
        ("locomo", None, None),
        ("longmemeval", "s_cleaned", None),
        ("halumem", "medium", 1),
        ("beam", "100k", 1),
        ("membench", "0_10k", 1),
        ("membench", "0_10k", None),
    ):
        dataset = get_adapter(name, root, variant=variant).load(limit=limit)
        assert dataset.conversations
        assert all(conversation.questions for conversation in dataset.conversations)

    locomo = get_adapter("locomo", root).load()
    assert sum(len(conversation.questions) for conversation in locomo.conversations) == 1540
    assert locomo.metadata["mapped_six_capability_question_count"] == 1444
    assert locomo.metadata["unmapped_question_count"] == 96

    membench_one = get_adapter("membench", root, variant="0_10k").load(limit=1)
    assert len(membench_one.conversations) == 1

    halumem_one = get_adapter("halumem", root, variant="medium").load(limit=1)
    assert halumem_one.metadata["streaming"] is True
    assert any(
        ga.metadata.get("key_memory_points")
        for conv in halumem_one.conversations
        for ga in conv.gold_answers.values()
    )
