"""配置注入引擎：全局默认 (`configs/application.yaml`) + Benchmark 专属 (`configs/benchmarks/*.yaml`)。

优先级：
1. 全局默认 (`configs/application.yaml`)；
2. Benchmark 专属覆盖 (`configs/benchmarks/<name>.yaml` 或内联 `benchmarks.<name>`)；
3. 运行时 `overrides` 与 CLI 显式参数。

支持 `.env` 自动加载与 `${ENV_VAR:default}` 嵌套占位符解析，并提供脱敏配置快照输出。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, TypeVar

import yaml
from dotenv import load_dotenv

from .exceptions import ConfigurationError

T = TypeVar("T")

_INNER_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^{}]*)|:([^{}]*))?\}")


def resolve_placeholders(value: Any, env: dict[str, str] | None = None) -> Any:
    """递归解析字符串、字典或列表中的 `${ENV_VAR:default}` 占位符。"""
    env_map = env if env is not None else os.environ
    if isinstance(value, dict):
        return {k: resolve_placeholders(v, env_map) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_placeholders(v, env_map) for v in value]
    if not isinstance(value, str):
        return value

    result = value
    for _ in range(5):
        if "${" not in result:
            break

        def _repl(match: re.Match[str]) -> str:
            var_name = match.group(1)
            fallback = match.group(2) if match.group(2) is not None else (match.group(3) or "")
            raw = env_map.get(var_name)
            return raw.strip() if (raw is not None and raw.strip() != "") else fallback

        updated = _INNER_PLACEHOLDER_RE.sub(_repl, result)
        if updated == result:
            break
        result = updated
    return result


def deep_merge(base: dict[str, Any], override: dict[str, Any] | None) -> dict[str, Any]:
    """递归深度合并两个配置字典（`override` 中非空键值覆盖 `base` 同名键）。"""
    merged = dict(base)
    if not override:
        return merged
    for k, v in override.items():
        if v is None:
            continue
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def bind_dataclass(cls: type[T], data: dict[str, Any] | None) -> T:
    """将字典键值反射绑定到目标 Dataclass。"""
    source = data or {}
    kwargs: dict[str, Any] = {}
    for f in fields(cls):  # type: ignore[arg-type]
        if f.name in source and source[f.name] is not None:
            val = source[f.name]
            if f.type in ("float", "float | None", float) and not isinstance(val, float):
                val = float(val)
            elif f.type in ("int", "int | None", int) and not isinstance(val, int):
                val = int(val)
            elif f.type in ("str", "str | None", str) and not isinstance(val, str):
                val = str(val)
            kwargs[f.name] = val
    return cls(**kwargs)


@dataclass(frozen=True)
class LLMProperties:
    """单角色 LLM 客户端配置属性（支持全局默认 + Benchmark 级细粒度覆盖）。"""

    api_key: str = field(default="", repr=False)
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini"
    temperature: float = 0.0
    max_tokens: int = 4096
    timeout_seconds: float = 60.0
    max_retries: int = 2
    max_context_tokens: int | None = None

    def require_api_key(self) -> str:
        """在实际发起网络请求前校验 API Key 是否已配置。"""
        if not self.api_key.strip():
            raise ConfigurationError(
                "Missing LLM API key. Set API_KEY in .env."
            )
        return self.api_key

    def to_redacted_dict(self) -> dict[str, Any]:
        """导出不含明文密钥的 LLM 配置字典（用于日志、快照与 CLI 检查）。"""
        data = asdict(self)
        data["api_key"] = "***REDACTED***" if self.api_key.strip() else ""
        return data

    def semantic_dict(self) -> dict[str, Any]:
        """导出决定评测语义的 LLM 配置字段（不含密钥、超时、重试或并发等运行参数）。"""
        return {
            "base_url": self.base_url,
            "model": self.model,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "max_context_tokens": self.max_context_tokens,
        }


@dataclass(frozen=True)
class PromptProperties:
    """回答生成与裁判评分的 Prompt 模板数据属性。"""

    answer_system: str = "You are a helpful question-answering assistant."
    answer_user: str = (
        "[Retrieved Memory Context]\n{memory_context}\n\n"
        "[Question Time]: {question_time}\n[Question]: {question}\n\nAnswer:"
    )
    judge_system: str = (
        'You are an impartial judge. Return JSON: '
        '{"reason": "step-by-step reasoning", "verdict": "CORRECT"|"WRONG"|"UNDECIDABLE"}'
    )
    judge_user: str = (
        "[Question]: {question}\n[Question Time]: {question_time}\n"
        "[Gold Answer]: {gold_answer}\n[Predicted Answer]: {predicted_answer}"
    )
    task_answer_prompts: dict[str, str] = field(default_factory=dict)
    task_judge_prompts: dict[str, str] = field(default_factory=dict)

    def get_answer_user(self, category: str | None = None) -> str:
        """根据题型获取针对性 Answer User 提示词模板，未匹配则降级为默认 `answer_user`。"""
        if category:
            cat_key = str(category).strip()
            if cat_key in self.task_answer_prompts:
                return self.task_answer_prompts[cat_key]
            cat_norm = cat_key.lower().replace("_", "-")
            for k, v in self.task_answer_prompts.items():
                if k.lower().replace("_", "-") == cat_norm:
                    return v
            for k, v in self.task_answer_prompts.items():
                k_norm = k.lower().replace("_", "-")
                if cat_norm in k_norm or k_norm in cat_norm:
                    return v
        return self.answer_user

    def get_judge_system(self, category: str | None = None) -> str:
        """根据题型获取针对性 Judge System 提示词模板，未匹配则降级为默认 `judge_system`。"""
        if category:
            cat_key = str(category).strip()
            if cat_key in self.task_judge_prompts:
                return self.task_judge_prompts[cat_key]
            cat_norm = cat_key.lower().replace("_", "-")
            for k, v in self.task_judge_prompts.items():
                if k.lower().replace("_", "-") == cat_norm:
                    return v
            for k, v in self.task_judge_prompts.items():
                k_norm = k.lower().replace("_", "-")
                if cat_norm in k_norm or k_norm in cat_norm:
                    return v
        return self.judge_system

    def answer_prompt_sha256(self) -> str:
        """计算 Answer 阶段提示词模板的内容指纹。"""
        payload = {
            "answer_system": self.answer_system,
            "answer_user": self.answer_user,
            "task_answer_prompts": self.task_answer_prompts,
        }
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()

    def judge_prompt_sha256(self) -> str:
        """计算 Judge 阶段提示词模板的内容指纹。"""
        payload = {
            "judge_system": self.judge_system,
            "judge_user": self.judge_user,
            "task_judge_prompts": self.task_judge_prompts,
        }
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()

    def prompt_sha256(self) -> str:
        """计算全部 Answer+Judge 提示词模板指纹。"""
        return hashlib.sha256(
            json.dumps(asdict(self), ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()


@dataclass(frozen=True)
class BenchmarkProfile:
    """单个 Benchmark 经过层级继承与覆盖合并后的完整配置包。"""

    benchmark_name: str
    answer_llm: LLMProperties
    judge_llm: LLMProperties
    prompts: PromptProperties
    default_variant: str = "default"
    streaming: bool = False
    default_metrics: tuple[str, ...] = ("f1",)

    def to_redacted_dict(self) -> dict[str, Any]:
        """导出可安全落盘/展示的脱敏配置快照。"""
        return {
            "benchmark_name": self.benchmark_name,
            "default_variant": self.default_variant,
            "streaming": self.streaming,
            "default_metrics": list(self.default_metrics),
            "answer_llm": self.answer_llm.to_redacted_dict(),
            "judge_llm": self.judge_llm.to_redacted_dict(),
            "prompts": asdict(self.prompts),
        }

    def protocol_snapshot(self) -> dict[str, Any]:
        """导出用于协议一致性与跨实验兼容性校验的完整非密钥快照。"""
        return {
            "benchmark_name": self.benchmark_name,
            "default_variant": self.default_variant,
            "streaming": self.streaming,
            "default_metrics": list(self.default_metrics),
            "answer_llm": self.answer_llm.semantic_dict(),
            "judge_llm": self.judge_llm.semantic_dict(),
            "answer_prompt_sha256": self.prompts.answer_prompt_sha256(),
            "judge_prompt_sha256": self.prompts.judge_prompt_sha256(),
            "prompt_sha256": self.prompts.prompt_sha256(),
            "prompts": asdict(self.prompts),
        }


@dataclass(frozen=True)
class AppConfig:
    """配置容器：负责解析层级覆盖并向外提供强类型配置与脱敏快照。"""

    project_root: Path
    raw: dict[str, Any]
    source_files: tuple[str, ...] = ()

    @property
    def data_root(self) -> Path:
        return self.project_root / "data"

    @property
    def outputs_root(self) -> Path:
        return self.project_root / "outputs"

    def profile(
        self,
        benchmark_name: str = "default",
        *,
        overrides: dict[str, Any] | None = None,
    ) -> BenchmarkProfile:
        """合成指定 Benchmark 的完整配置（全局默认 -> `benchmarks.<name>` 覆盖 -> `overrides` 覆盖）。"""
        key = benchmark_name.strip().lower()
        base_llm = self.raw.get("llm") or {}
        base_prompts = dict(self.raw.get("prompts") or {})
        if isinstance(base_prompts.get("default"), dict):
            base_prompts = dict(base_prompts["default"])

        bench_section = (self.raw.get("benchmarks") or {}).get(key) or {}
        merged_llm = deep_merge(base_llm, bench_section.get("llm"))
        merged_prompts = deep_merge(base_prompts, bench_section.get("prompts"))

        raw_prompts_root = self.raw.get("prompts") or {}
        if key in raw_prompts_root and isinstance(raw_prompts_root[key], dict):
            merged_prompts = deep_merge(merged_prompts, raw_prompts_root[key])

        default_variant = str(bench_section.get("variant") or "default").strip() or "default"
        streaming = bool(bench_section.get("streaming", False))
        raw_metrics = bench_section.get("metrics")
        if isinstance(raw_metrics, list) and raw_metrics:
            default_metrics = tuple(str(m).strip() for m in raw_metrics if str(m).strip())
        else:
            default_metrics = ("f1",)

        if overrides:
            if "llm" in overrides:
                merged_llm = deep_merge(merged_llm, overrides["llm"])
            if "prompts" in overrides:
                merged_prompts = deep_merge(merged_prompts, overrides["prompts"])
            if overrides.get("variant"):
                default_variant = str(overrides["variant"]).strip()
            if "streaming" in overrides and overrides["streaming"] is not None:
                streaming = bool(overrides["streaming"])

        return BenchmarkProfile(
            benchmark_name=key,
            answer_llm=bind_dataclass(LLMProperties, merged_llm.get("answer")),
            judge_llm=bind_dataclass(LLMProperties, merged_llm.get("judge")),
            prompts=bind_dataclass(PromptProperties, merged_prompts),
            default_variant=default_variant,
            streaming=streaming,
            default_metrics=default_metrics,
        )

    def llm(
        self,
        role: str = "answer",
        benchmark_name: str = "default",
        *,
        overrides: dict[str, Any] | None = None,
    ) -> LLMProperties:
        """获取经 Benchmark 覆盖合并后的 `answer` 或 `judge` LLM 配置。"""
        clean_role = role.removesuffix("_llm").strip().lower()
        prof = self.profile(benchmark_name, overrides={"llm": {clean_role: overrides}} if overrides else None)
        return prof.judge_llm if clean_role == "judge" else prof.answer_llm

    def prompts(
        self,
        benchmark_name: str = "default",
        *,
        overrides: dict[str, Any] | None = None,
    ) -> PromptProperties:
        """获取经 Benchmark 覆盖合并后的 `PromptProperties`。"""
        return self.profile(
            benchmark_name,
            overrides={"prompts": overrides} if overrides else None,
        ).prompts

    def redacted_snapshot(self, benchmark_name: str | None = None) -> dict[str, Any]:
        """返回脱敏后的有效配置快照，供排查配置来源与持久化。"""
        if benchmark_name:
            return {
                "source_files": list(self.source_files),
                "profile": self.profile(benchmark_name).to_redacted_dict(),
            }
        names = sorted((self.raw.get("benchmarks") or {}).keys())
        return {
            "source_files": list(self.source_files),
            "default": self.profile("default").to_redacted_dict(),
            "benchmarks": {name: self.profile(name).to_redacted_dict() for name in names},
        }

    def shared_protocol_baseline(self) -> dict[str, Any]:
        """导出全局共享的 Answer/Judge 模型语义基线，用于跨 Benchmark 兼容性校验。"""
        default_prof = self.profile("default")
        return {
            "answer_llm": default_prof.answer_llm.semantic_dict(),
            "judge_llm": default_prof.judge_llm.semantic_dict(),
        }


def load_app_config(
    project_root: str | Path = ".",
    config_path: str | Path | None = None,
) -> AppConfig:
    """加载 `.env`、`configs/application.yaml` 与 `configs/benchmarks/*.yaml` 并展开占位符。"""
    root = Path(project_root).expanduser().resolve()
    dotenv_file = root / ".env"
    if dotenv_file.is_file():
        load_dotenv(dotenv_file, override=False)

    source_files: list[str] = []
    repo_configs_dir = Path(__file__).resolve().parents[3] / "configs"
    local_app_yaml = root / "configs" / "application.yaml"
    local_bench_dir = root / "configs" / "benchmarks"
    use_bundled_configs = (
        config_path is None
        and not local_app_yaml.is_file()
        and not local_bench_dir.is_dir()
        and repo_configs_dir.is_dir()
    )

    yaml_file = (
        Path(config_path)
        if config_path
        else (repo_configs_dir / "application.yaml" if use_bundled_configs else local_app_yaml)
    )
    if yaml_file.is_file():
        raw_loaded = yaml.safe_load(yaml_file.read_text(encoding="utf-8")) or {}
        if not isinstance(raw_loaded, dict):
            raise ConfigurationError(f"Config YAML must be a mapping: {yaml_file}")
        source_files.append(str(yaml_file))
    else:
        raw_loaded = {}

    raw_merged: dict[str, Any] = dict(raw_loaded)
    if config_path is None:
        bench_dir = repo_configs_dir / "benchmarks" if use_bundled_configs else local_bench_dir
        if bench_dir.is_dir():
            bench_profiles = dict(raw_merged.get("benchmarks") or {})
            for bench_file in sorted(bench_dir.glob("*.yaml")):
                if not bench_file.is_file():
                    continue
                bench_data = yaml.safe_load(bench_file.read_text(encoding="utf-8")) or {}
                if not isinstance(bench_data, dict):
                    raise ConfigurationError(f"Benchmark config must be a mapping: {bench_file}")
                bench_name = bench_file.stem.strip().lower()
                bench_profiles[bench_name] = deep_merge(
                    bench_profiles.get(bench_name) or {},
                    bench_data,
                )
                source_files.append(str(bench_file))
            if bench_profiles:
                raw_merged["benchmarks"] = bench_profiles

    resolved = resolve_placeholders(raw_merged)
    return AppConfig(
        project_root=root,
        raw=resolved if isinstance(resolved, dict) else {},
        source_files=tuple(source_files),
    )


@dataclass(frozen=True)
class SuiteBenchmarkSpec:
    """固定融合套件中单个 Benchmark 的版本、流式特性、主指标与完整题池契约。"""

    benchmark_name: str
    variant: str
    streaming: bool
    primary_metric: str
    expected_native_questions: int | None = None
    expected_mapped_questions: int | None = None
    expected_question_set_sha256: str | None = None
    scope_note: str = ""


@dataclass(frozen=True)
class SuiteConfig:
    """固定融合评测套件定义 (`configs/suite.yaml`)。"""

    suite_name: str
    protocol_version: str
    score_scale: str
    aggregation: str
    capabilities: tuple[str, ...]
    benchmarks: dict[str, SuiteBenchmarkSpec]
    source_file: str


def load_suite_config(
    project_root: str | Path = ".",
    suite_path: str | Path | None = None,
) -> SuiteConfig:
    """加载 `configs/suite.yaml` 融合套件定义；若工作目录缺失则回退包旁 `configs/suite.yaml`。"""
    root = Path(project_root).expanduser().resolve()
    if suite_path is not None:
        target = Path(suite_path).expanduser().resolve()
    else:
        local_candidate = root / "configs" / "suite.yaml"
        repo_candidate = Path(__file__).resolve().parents[3] / "configs" / "suite.yaml"
        target = local_candidate if local_candidate.is_file() else repo_candidate

    if not target.is_file():
        raise ConfigurationError(f"Suite config file not found: {target}")

    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigurationError(f"Suite config must be a mapping: {target}")

    raw_benchmarks = raw.get("benchmarks")
    if not isinstance(raw_benchmarks, dict) or not raw_benchmarks:
        raise ConfigurationError(f"Suite config missing 'benchmarks' mapping: {target}")

    specs: dict[str, SuiteBenchmarkSpec] = {}
    for bench_name, item in raw_benchmarks.items():
        if not isinstance(item, dict):
            raise ConfigurationError(f"Suite benchmark spec '{bench_name}' must be a mapping")
        key = str(bench_name).strip().lower()
        raw_native = item.get("expected_native_questions")
        raw_mapped = item.get("expected_mapped_questions")
        raw_qsha = item.get("expected_question_set_sha256")
        specs[key] = SuiteBenchmarkSpec(
            benchmark_name=key,
            variant=str(item.get("variant") or "default").strip(),
            streaming=bool(item.get("streaming", False)),
            primary_metric=str(item.get("primary_metric") or "llm_judge").strip(),
            expected_native_questions=(
                int(raw_native) if raw_native is not None else None
            ),
            expected_mapped_questions=(
                int(raw_mapped) if raw_mapped is not None else None
            ),
            expected_question_set_sha256=(
                str(raw_qsha).strip()
                if raw_qsha is not None and str(raw_qsha).strip()
                else None
            ),
            scope_note=str(item.get("scope_note") or "").strip(),
        )

    caps = tuple(str(c).strip() for c in (raw.get("capabilities") or []) if str(c).strip())
    return SuiteConfig(
        suite_name=str(raw.get("suite_name") or "membridge_6cap_v1").strip(),
        protocol_version=str(raw.get("protocol_version") or "1.0").strip(),
        score_scale=str(raw.get("score_scale") or "0..1").strip(),
        aggregation=str(raw.get("aggregation") or "micro_average").strip(),
        capabilities=caps,
        benchmarks=specs,
        source_file=str(target),
    )
