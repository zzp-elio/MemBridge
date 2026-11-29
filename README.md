# MemBridge

**A controlled client-server evaluation framework for long-term AI agent memory systems.**

[![Tests](https://github.com/zzp-elio/MemBridge/actions/workflows/tests.yml/badge.svg)](https://github.com/zzp-elio/MemBridge/actions/workflows/tests.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

English | [简体中文](README_zh.md)

MemBridge evaluates arbitrary long-term memory implementations against a single controlled baseline: identical datasets, answer prompts, answer LLM, judge protocol, and reporting rules. Any memory system only needs to expose two HTTP endpoints (`POST /ingest` and `POST /retrieve`), while MemBridge orchestrates data loading, chronological session delivery, answering, offline scoring, and standardized reports.

- **Five benchmarks, one interface**: LoCoMo, LongMemEval, BEAM, MemBench, and HaluMem (**9,307** native QA / **5,776** 6-capability fusion QA).
- **Strict isolation & anti-leakage**: Explicit JSON field whitelist; gold answers, labels, and rubrics never leave MemBridge.
- **Stage separation & low-cost iteration**: Supports `ingest`, `ingest --resume`, `query`, offline `answer` / `eval`, and `aggregate`.
- **Live progress & structured observability**: Non-intrusive Rich progress bars on `stderr`, pure JSON on `stdout`, plus redacted `logs/run.log` & `logs/events.jsonl`.

![MemBridge Architecture](assets/architecture.svg)

---

## Supported Benchmarks

| Benchmark | Default Variant | Native QA | 6-Capability Fusion | Protocol & Scoring Highlights |
|---|---:|---:|---:|---|
| **LoCoMo** | `locomo10` | 1,540 | 1,444 | Categories 1–4 (excluding category 5 without gold answers); community semantic `llm_judge` + token `f1` |
| **LongMemEval** | `s_cleaned` | 500 | 500 | Task-specific judge prompts & abstention (`_abs`) handling; preserves both micro-mean and task-averaged scores |
| **BEAM** | `100k` | 400 | 280 | Fine-grained per-rubric scoring (mean per question); `event_ordering` alignment reported as separate native metrics |
| **MemBench** | `0_10k` | 3,400 | 1,600 | Multiple-choice options (`A`/`B`/`C`/`D`) judged by whole-token `exact_match` |
| **HaluMem** | `medium` | 3,467 | 1,952 | Strict interleaved `ingest -> retrieve` causality per `after_session_id`; QA subset with `key_memory_points` judge |
| **Total** | — | **9,307** | **5,776** | Native reports cover all 9,307 questions; unified fusion pools 5,776 capability-mapped questions with equal weight |

> Detailed upstream origins, implemented protocols, and scope boundaries are documented in [Benchmark Protocols](docs/research/benchmark-protocols.md).

---

## Quick Start

Requires Python 3.11+, [uv](https://docs.astral.sh/uv/), and an OpenAI-compatible Chat Completions endpoint.

### 1. Install and Configure

```bash
git clone https://github.com/zzp-elio/MemBridge.git
cd MemBridge
uv sync

cp .env.example .env
# Edit .env to set API_KEY, BASE_URL (optional), and MODEL_NAME
```

Verify effective resolved configuration (`api_key` redacted as `***REDACTED***`) without making any network requests:

```bash
uv run membridge run -b beam --print-config
```

> If you invoke an editable install from outside the repository root, pass `--project-root /path/to/MemBridge` so MemBridge can locate [`configs/application.yaml`](configs/application.yaml) and [`configs/suite.yaml`](configs/suite.yaml).

### 2. Run the Curated 12-Question Smoke Check

No external dataset download is needed for `--smoke`: MemBridge bundles compact raw-format smoke fixtures under `src/memory_benchmark/fixtures/smoke/data/`.

```bash
# Terminal 1: Start the built-in dependency-free reference HTTP server
uv run python examples/memory_server.py --port 8000

# Terminal 2: Run the 5-benchmark smoke suite (2 concurrent conversations)
uv run membridge run \
  -b all \
  --smoke \
  -u http://127.0.0.1:8000 \
  --server-method reference-echo --server-version demo-v1 \
  -w 2 \
  --run-id smoke_demo_01
```

> **Note**: `examples/memory_server.py` stores turns in memory for interface checks only. With default metrics, the 5-benchmark `--smoke` run triggers 14 `/ingest` calls, 12 `/retrieve` calls, 12 Answer calls, 13 JSON Judge calls, plus BEAM `event_ordering` alignment calls against your configured `.env` LLM endpoint. Results under `outputs/smoke_demo_01__*` and `outputs/smoke_demo_01_aggregate.json` are marked `formal_eligible=false`.

![Offline Smoke Terminal Progress](assets/terminal-progress-smoke.svg)

*Capture from an offline smoke run against the local reference HTTP echo server and a synthetic OpenAI stub (`score=0.0000`, `12/12` scored), illustrating live Rich progress bars on `stderr`, dual progress tracking during HaluMem streaming evaluation, and `stdout` JSON isolation—not real system accuracy.*

---

## Connect Your Memory System

Your Memory Server runs as an independent HTTP service (local process or Docker container) implementing:

- `POST /ingest`: Accepts `{ "isolation_key": str, "session": { "session_id", "session_time", "turns": [...] } }` and returns `Result[None]` (`code: 200`). Maintain storage partitioned by `isolation_key` and treat duplicate `(isolation_key, session_id)` batches idempotently.
- `POST /retrieve`: Accepts `{ "isolation_key": str, "query": str, "question_time": str | null }` and returns `Result[{ "formatted_memory": str }]`. Returned text feeds MemBridge's shared `FrameworkAnswerReader`.

![Execution & Concurrency Model](assets/execution-concurrency.svg)

- **Minimal Echo Example**: [examples/memory_server.py](examples/memory_server.py)
- **Containerized Reference Integration (Mem0 OSS 2.0.4 + Qdrant)**: [integrations/mem0/README.md](integrations/mem0/README.md) — validated end-to-end on the 12-question `--smoke` suite at `w=2` using `gpt-4o-mini` and `text-embedding-3-small` for pipeline and Docker connectivity only (full 9,307-question evaluation has not been executed).
- **Full JSON Payloads, Artifact Layout & CLI Flags**: [CLI & Artifacts Reference](docs/guide/cli-and-artifacts.md) and [Pipeline & Concurrency Guide](docs/guide/pipeline-and-concurrency.md).

---

## Common Workflows

### Download Full Datasets

Datasets live in the ignored `data/` directory (only needed beyond `--smoke`):

```bash
pip install -U huggingface_hub
hf auth login

# Download on demand or omit --include to fetch the full ~5.6 GB bundle
hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "locomo/**" --local-dir data
cd data && shasum -a 256 -c checksums.sha256
```

### Run Benchmarks & Staged Pipelines

> Full 5-benchmark suite runs (`-b all`) process **9,307** native questions (**5,776** capability-mapped) across Answer and Judge models. Confirm connectivity and cost budget with `--smoke` first.

```bash
# 1. Single benchmark end-to-end
uv run membridge run -b locomo -u http://127.0.0.1:8002 --server-method my-mem --server-version v1.0 -w 4 --run-id mymem_locomo_v1

# 2. Full 5-benchmark suite + automatic outputs/mymem_suite_v1_aggregate.json
uv run membridge run -b all -u http://127.0.0.1:8002 --server-method my-mem --server-version v1.0 -w 4 --run-id mymem_suite_v1

# 3. Staged static execution (locomo, longmemeval, beam, membench only; halumem rejects ingest/query)
uv run membridge ingest -b beam -u http://127.0.0.1:8002 --server-method my-mem --server-version v1.0 -w 4 --run-id mymem_beam_01
# Optional replay from start for an incomplete static ingest run (requires server-side idempotency):
uv run membridge ingest --resume -b beam -u http://127.0.0.1:8002 -w 4 --run-id mymem_beam_01
# Retrieve + generate answers against persisted server memory:
uv run membridge query -b beam -u http://127.0.0.1:8002 -w 4 --run-id mymem_beam_01
# Offline evaluation (0 Memory Server calls):
uv run membridge eval --run-dir outputs/mymem_beam_01 -w 4

# 4. Re-answer with a different Answer LLM prompt/model using saved formatted_memory (0 Memory Server calls)
uv run membridge answer --run-dir outputs/mymem_beam_01 -w 4
uv run membridge eval --run-dir outputs/mymem_beam_01 --metrics llm_judge -w 4

# 5. Formal 6-capability aggregation (all 5 suite benchmarks must pass consistency checks)
uv run membridge aggregate \
  --runs outputs/mymem_locomo outputs/mymem_longmemeval outputs/mymem_beam outputs/mymem_membench outputs/mymem_halumem \
  --output outputs/mymem_formal_fusion.json
```

---

## Six-Capability Fusion Overview

Formal fusion selects **5,776** equal-weight questions mapped from [`configs/suite.yaml`](configs/suite.yaml) across six core agent memory capabilities:

| Capability | Representative Evaluation Coverage |
|---|---|
| **Factual Recall** | LoCoMo single-hop (cat 4), LongMemEval user/assistant facts, BEAM `information_extraction`, MemBench `simple`, HaluMem `Basic Fact Checking` |
| **Multi-Hop Synthesis** | LoCoMo multi-hop (cat 1), LongMemEval `multi-session`, BEAM `multi_session_reasoning`, MemBench `aggregative`/`comparative`, HaluMem multi-hop |
| **Temporal & Ordering** | LoCoMo temporal (cat 2), LongMemEval `temporal-reasoning`, BEAM `temporal_reasoning` & `event_ordering` |
| **Memory Update** | Latest valid fact retention across LongMemEval, BEAM, MemBench, and HaluMem state updates |
| **Refusal & Boundary** | Abstention & hallucination boundary (`_abs`, `abstention`, HaluMem `Memory Boundary`) |
| **Personalization** | LongMemEval `single-session-preference`, BEAM `preference_following` |

Other categories (such as LoCoMo open-domain cat 3, BEAM summarization/instruction/contradiction, MemBench `highlevel`/`noisy`/`post_processing`, and HaluMem `Memory Conflict`/`Generalization & Application`) are preserved in native per-benchmark reports. See [Experiments & Reporting Guide](docs/guide/experiments-and-reporting.md).

---

## Development & Tests

Default automated tests run strictly offline using mock providers, loopback HTTP servers, and synthetic LLM stubs—no external API keys or dataset downloads required:

```bash
uv sync --group dev
uv run pytest -v

# Isolated check for the Mem0 OSS FastAPI wrapper (mem0ai==2.0.4)
uv run --isolated --no-project --with-requirements integrations/mem0/requirements.txt --with pytest python -m pytest -v integrations/mem0/test_app.py
```

Documentation index:
- [System Architecture](docs/architecture.md)
- [Technical Guide Index](docs/guide/README.md) · [CLI & Artifacts Reference](docs/guide/cli-and-artifacts.md)
- [Benchmark Protocols](docs/research/benchmark-protocols.md) · [Mem0 Integration Research](docs/research/mem0-integration.md)
- [Testing & Verification Boundaries](docs/testing.md)

---

## License & Upstream Datasets

MemBridge framework code is licensed under the **Apache License 2.0** (see [LICENSE](LICENSE)).

Bundled files under `src/memory_benchmark/fixtures/smoke/data/` are tiny schema-verification fixtures only. External benchmark datasets downloaded into `data/` remain governed by their respective upstream authors and licenses:

| Upstream Benchmark | Repository | Code / Dataset License Notice |
|---|---|---|
| LoCoMo | [snap-research/locomo](https://github.com/snap-research/locomo) | **CC BY-NC 4.0** (non-commercial) |
| LongMemEval | [xiaowu0162/LongMemEval](https://github.com/xiaowu0162/LongMemEval) | **MIT** |
| BEAM | [mohammadtaqi/BEAM](https://github.com/mohammadtaqi/BEAM) | **MIT** |
| MemBench | [import-myself/Membench](https://github.com/import-myself/Membench) | Repo badge states **MIT**; dataset redistribution terms not independently verified |
| HaluMem | [MemTensor/HaluMem](https://github.com/MemTensor/HaluMem) | **CC-BY-NC-ND 4.0** (non-commercial, no derivatives) |
