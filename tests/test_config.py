"""全局、Benchmark 专属 profile、Suite 套件加载、环境变量解析与密钥脱敏测试。"""

from __future__ import annotations

import json
from pathlib import Path
import tomllib

import pytest

import memory_benchmark
from memory_benchmark.__main__ import main as cli_main
from memory_benchmark.core import (
    LLMProperties,
    bind_dataclass,
    load_app_config,
    load_suite_config,
    resolve_placeholders,
)

pytestmark = pytest.mark.unit


def test_placeholder_resolution_and_dataclass_binding() -> None:
    env = {"OPENAI_API_KEY": "sk-test-env", "JUDGE_LLM_MODEL": "claude-opus-4"}
    raw = {
        "api_key": "${ANSWER_LLM_API_KEY:${OPENAI_API_KEY:}}",
        "model": "${JUDGE_LLM_MODEL:gpt-4o-mini}",
        "temperature": "0.2",
    }
    resolved = resolve_placeholders(raw, env=env)
    props = bind_dataclass(LLMProperties, resolved)
    assert props.api_key == "sk-test-env"
    assert props.model == "claude-opus-4"
    assert props.temperature == 0.2


def test_split_yaml_hierarchy_suite_and_overrides() -> None:
    app_cfg = load_app_config(".")
    assert any(p.endswith("configs/application.yaml") for p in app_cfg.source_files)
    for name in ("locomo", "longmemeval", "beam", "membench", "halumem"):
        assert any(p.endswith(f"configs/benchmarks/{name}.yaml") for p in app_cfg.source_files)

    default_prof = app_cfg.profile("default")
    membench_prof = app_cfg.profile("membench")
    beam_prof = app_cfg.profile(
        "beam",
        overrides={
            "llm": {"answer": {"temperature": 0.35}, "judge": {"temperature": 0.1}},
            "prompts": {"judge_system": "Custom Beam Judge Rubric"},
        },
    )

    assert default_prof.answer_llm.max_tokens == 512
    assert membench_prof.answer_llm.max_tokens == 1024
    assert membench_prof.default_variant == "0_10k"
    assert membench_prof.default_metrics == ("exact_match",)
    assert "A, B, C, or D" in membench_prof.prompts.answer_system
    assert membench_prof.prompts.judge_system == default_prof.prompts.judge_system

    assert beam_prof.answer_llm.max_tokens == 1024
    assert beam_prof.answer_llm.temperature == 0.35
    assert beam_prof.judge_llm.temperature == 0.1
    assert beam_prof.judge_llm.max_tokens >= 4096
    assert beam_prof.prompts.judge_system == "Custom Beam Judge Rubric"

    assert app_cfg.profile("halumem").streaming is True
    assert app_cfg.profile("locomo").streaming is False

    suite_cfg = load_suite_config(".")
    assert set(suite_cfg.benchmarks.keys()) == {"locomo", "longmemeval", "beam", "membench", "halumem"}
    assert suite_cfg.aggregation == "micro_average"
    assert suite_cfg.benchmarks["membench"].primary_metric == "exact_match"
    assert suite_cfg.benchmarks["halumem"].streaming is True


def test_api_key_redaction_and_print_config_cli(capsys: pytest.CaptureFixture[str]) -> None:
    secret_props = LLMProperties(api_key="sk-secret-value-12345")
    assert "sk-secret-value-12345" not in repr(secret_props)
    assert secret_props.to_redacted_dict()["api_key"] == "***REDACTED***"
    assert "api_key" not in secret_props.semantic_dict()

    rc = cli_main(["run", "-b", "beam", "--print-config"])
    assert rc == 0
    snap = json.loads(capsys.readouterr().out)
    assert snap["profile"]["benchmark_name"] == "beam"
    assert snap["profile"]["default_variant"] == "100k"
    assert snap["profile"]["default_metrics"] == ["llm_judge"]


def test_package_version_matches_pyproject() -> None:
    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    pyproject_ver = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))["project"]["version"]
    assert memory_benchmark.__version__ == pyproject_ver == "0.2.0"
