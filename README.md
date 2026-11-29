<div align="center">
  <img src="assets/membridge-mark.svg" alt="MemBridge" width="72" />
  <h1>MemBridge</h1>
  <p><strong>One interface. Five benchmarks. Comparable memory evaluations.</strong></p>
  <p>A lightweight evaluation framework for long-term memory systems in AI agents.</p>
  <p>
    <a href="https://github.com/zzp-elio/MemBridge/actions/workflows/tests.yml"><img alt="Tests" src="https://github.com/zzp-elio/MemBridge/actions/workflows/tests.yml/badge.svg" /></a>
    <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&amp;logoColor=white" />
    <a href="LICENSE"><img alt="Apache-2.0" src="https://img.shields.io/badge/License-Apache--2.0-blue" /></a>
  </p>
  <p><a href="#quick-start">Quick start</a> · <a href="#benchmarks">Benchmarks</a> · <a href="#connect-a-memory-system">Integration</a> · <a href="#documentation">Docs</a> · <a href="README_zh.md">简体中文</a></p>
</div>

## Why MemBridge?

Evaluating a memory system should not require rebuilding an evaluation pipeline for every new method. MemBridge separates the system under test from the benchmark, answer model and evaluator, so different memory implementations can be compared under the same protocol **within each benchmark**.

The memory system implements two HTTP endpoints. MemBridge handles the rest: loading history, scheduling sessions, retrieving memory, generating answers, scoring and reporting.

![System architecture: benchmarks, MemBridge, external memory server, answer model, evaluator and reports](assets/architecture.svg)

| | What you get |
| --- | --- |
| **Unified interface** | Connect a memory service without changing its internal algorithms. |
| **Native and cross-benchmark evaluation** | Five benchmark adapters, native scoring and a fixed six-capability fusion suite. |
| **Reusable experiments** | Separate ingestion, retrieval, answering and scoring where supported; reuse saved artifacts. |
| **Engineering-ready CLI** | Conversation-level concurrency, live progress, structured logs and explicit static ingest replay. |

## Quick start

**Requirements:** Python 3.11+, [uv](https://docs.astral.sh/uv/) and an OpenAI-compatible Chat Completions endpoint.

**1. Install and configure**

```bash
git clone https://github.com/zzp-elio/MemBridge.git
cd MemBridge
uv sync
cp .env.example .env
# Set API_KEY, BASE_URL and MODEL_NAME in .env
```

**2. Start a reference memory service**

```bash
uv run python examples/memory_server.py --port 8000
```

**3. Run the built-in smoke suite** in another terminal, from the repository root.

```bash
uv run membridge run -b all --smoke \
  -u http://127.0.0.1:8000 \
  --server-method reference-echo --server-version demo-v1 \
  -w 2 --run-id smoke_demo_01
```

No dataset download is needed. The suite contains **12 questions across five benchmarks** and sends 14 session-ingest requests in a clean run. The reference server stores text in memory only; the configured Answer and Judge models make real API calls and may incur charges.

![Actual terminal capture of the offline smoke suite](assets/terminal-progress-smoke.svg)

*Terminal capture from a local echo server and stub LLM run. It demonstrates live progress and pipeline completion, not real model accuracy. The real Mem0 smoke run is documented separately below.*

Results are saved in `outputs/smoke_demo_01__<benchmark>/` and `outputs/smoke_demo_01_aggregate.json`. Smoke reports are diagnostic, not formal benchmark scores. Use a new run ID for a new experiment.

> For an API-free check, run `uv run pytest -q`. To inspect the resolved, key-redacted configuration, run `uv run membridge run -b beam --print-config`. Run from the repository root or specify `--project-root`.

## Benchmarks

| Benchmark | Default variant | Native questions | Fusion questions | Scoring |
| --- | --- | ---: | ---: | --- |
| [LoCoMo](https://github.com/snap-research/locomo) | `locomo10` | 1,540 | 1,444 | Semantic judge, token F1 |
| [LongMemEval](https://github.com/xiaowu0162/LongMemEval) | `s_cleaned` | 500 | 500 | Task-specific judge, abstention |
| [BEAM](https://github.com/mohammadtavakoli78/BEAM) | `100k` | 400 | 280 | Per-rubric scoring, event ordering |
| [MemBench](https://github.com/import-myself/Membench) | `0_10k` | 3,400 | 1,600 | Multiple-choice exact match |
| [HaluMem](https://github.com/MemTensor/HaluMem) | `medium` | 3,467 | 1,952 | Streaming QA judge |
| **Total** | | **9,307** | **5,776** | |

Native reports preserve the original categories in the selected scope. The fusion suite pools 5,776 mapped questions with equal weight across **factual recall, multi-hop synthesis, temporal & ordering, memory update, refusal & boundary, and personalization**. Scores, coverage and efficiency are reported separately.

LoCoMo uses a community semantic judge and excludes category 5; HaluMem covers QA only; BEAM averages rubric scores and reports event-ordering metrics separately. See [benchmark protocols and differences](docs/research/benchmark-protocols.md) and the [reporting guide](docs/guide/experiments-and-reporting.md).

## Connect a memory system

Implement the following HTTP contract in your own process or container:

| Endpoint | Input | Output |
| --- | --- | --- |
| `POST /ingest` | `isolation_key`, complete Session with ordered turns | `Result[None]` |
| `POST /retrieve` | `isolation_key`, query, optional question time | `Result` containing `formatted_memory` |

The service must isolate memory by key and make successful writes available to subsequent retrievals. Gold answers and private annotations are not sent to it. Persistent server-side idempotency by `(isolation_key, session_id)` is required **only when using static ingest replay**; it is recommended for integrations in general.

See the [full JSON contract](docs/guide/cli-and-artifacts.md) and [minimal Python server](examples/memory_server.py).

### Try Mem0 OSS with Docker

A real reference integration is included: **Mem0 OSS 2.0.4 + Qdrant**, with persistent storage and a thin HTTP wrapper.

```bash
cp integrations/mem0/.env.example integrations/mem0/.env
# Set the memory extraction and embedding API configuration
(cd integrations/mem0 && docker compose up -d --build --wait)

uv run membridge run -b all --smoke \
  -u http://127.0.0.1:8002 \
  --server-method mem0 --server-version 2.0.4-oss -w 2
```

Configure the root `.env` for Answer/Judge as in Quick start. This command calls real LLM and embedding APIs. The reference integration completed all 12 smoke questions with `gpt-4o-mini` and `text-embedding-3-small`; this verifies the pipeline, not full-dataset accuracy.

[Mem0 setup, persistence and limitations](integrations/mem0/README.md) · [Real smoke verification record](docs/research/mem0-integration.md)

## Run experiments

Download the benchmarks you need from the [data repository](https://huggingface.co/datasets/BuptZZP/agentmemorybench-data) (subject to upstream licenses).

```bash
pip install -U huggingface_hub
hf download BuptZZP/agentmemorybench-data --repo-type dataset \
  --include "locomo/**" --local-dir data
```

Omit `--include` to download the complete bundle (~5.6 GB). A full run can incur substantial model costs; start with smoke.

```bash
# One benchmark
uv run membridge run -b locomo -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1 -w 4

# All five benchmarks
uv run membridge run -b all -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1 -w 4
```

![Conversation-level parallelism and static versus streaming execution](assets/execution-concurrency.svg)

| Command | Purpose |
| --- | --- |
| `run` | End-to-end evaluation |
| `ingest` / `ingest --resume` | Write static history; explicitly replay an incomplete ingest when the server supports it |
| `query` | Retrieve and answer after a completed static ingest |
| `answer` | Re-answer from saved memory without calling the memory service |
| `eval` | Score saved predictions without calling the memory service |
| `aggregate` | Combine explicitly selected compatible runs |

HaluMem interleaves ingestion and retrieval in temporal order; it does not support separate ingest/query or replay. Offline re-answering and judging may still call model APIs. Formal fusion requires the complete fixed suite and compatible protocols. See [CLI and staged workflows](docs/guide/cli-and-artifacts.md) and [experiment reuse](docs/guide/experiments-and-reporting.md).

## Inspect results

Each experiment saves a manifest, per-question predictions and scores, native reports, efficiency measurements, and logs under its own run directory. Live progress and warnings go to `stderr`; final JSON goes to `stdout`.

```text
outputs/<run_id>/
├── manifest.json
├── artifacts/     # Retrieved contexts, predictions and scores
├── checkpoints/   # Conversation completion state
├── summaries/     # Native reports and efficiency metrics
└── logs/         # run.log and events.jsonl
```

The framework records client-observed latency and returned-memory tokens; it does not infer a memory service's internal token costs. [Artifact reference](docs/guide/cli-and-artifacts.md).

## Documentation

| Start here | Reference |
| --- | --- |
| [System architecture](docs/architecture.md) | [HTTP contract, CLI and artifacts](docs/guide/cli-and-artifacts.md) |
| [Pipeline and concurrency](docs/guide/pipeline-and-concurrency.md) | [Experiment reuse and reporting](docs/guide/experiments-and-reporting.md) |
| [Benchmark protocols](docs/research/benchmark-protocols.md) | [Mem0 integration](integrations/mem0/README.md) |
| [Technical guide](docs/guide/README.md) | [Testing and validation boundaries](docs/testing.md) |

```bash
uv sync --group dev
uv run pytest -q
```

The default tests use local HTTP and mock models, without external model API calls. Full data-loading tests require local benchmark files. The 9,307-question real evaluation and cross-system comparisons have not been run.

## License & acknowledgements

MemBridge is released under [Apache-2.0](LICENSE). Thanks to the authors of LoCoMo, LongMemEval, BEAM, MemBench, HaluMem and Mem0. The benchmark links above point to their upstream projects.

External datasets and upstream implementations retain their respective license terms; the framework license does not grant dataset redistribution rights. See [upstream license notes](docs/research/benchmark-protocols.md) for scope and the unverified MemBench data redistribution terms.
