# MemBridge

> **Standardized C/S Evaluation Middleware & Gateway for AI Agent Long-Term Memory Systems**
>
> [English](README.md) | [简体中文](README_zh.md)

MemBridge unifies answer generation and evaluation scoring, requiring the memory system under test only to return raw memories. This isolates and benchmarks memory retention and retrieval quality directly—decoupled from proprietary answering models, custom prompts, or non-standardized scoring metrics across academic literature.

MemBridge and the external memory system operate in a **decoupled Client/Server (C/S) microservice architecture**:
The evaluation client acts as an orchestrator sending benchmark workloads (managing `Ingest` and `Retrieve`, and scoring answers), while the memory system under test runs as an independent HTTP service or Docker container exposing two standardized endpoints (`/ingest` and `/retrieve`).

---

## System Architecture

![MemBridge Architecture](assets/architecture_en.png)

The system is logically partitioned into three decoupled tiers:

1. **Benchmark & Data Tier**: Supports five major long-dialogue benchmarks: LoCoMo, LongMemEval, BEAM, MemBench, and HaluMem. Raw datasets are parsed through benchmark adapters into unified domain entities (`Conversation`, `Session`, `Turn`, and `Question`) preserving **all native benchmark questions** for independent evaluation, while tagging questions that map onto a standardized 6-capability taxonomy (`UnifiedCapability`).
2. **MemBridge Evaluation Middleware**: Operates as the evaluation controller, orchestrating session-level concurrent ingestion and retrieval (`ingest` $\rightarrow$ `retrieve`, plus interleaved streaming per `after_session_id` on HaluMem). Retrieved memories (`formatted_memory`) are safely injected into benchmark-specific prompt templates to generate answers via an Answer LLM, followed by objective and semantic scoring (`ExactMatch`, `F1`, and `LLMJudge`) and **dual-mode reporting** (native reports + pooled 6-capability micro-average fusion via `aggregate`).
3. **Isolated Memory Service (System Under Test)**: Runs as an independent HTTP microservice or Docker container. Treated by MemBridge as a **complete black box** communicating exclusively through `POST /ingest` (session-level writing) and `POST /retrieve` (query-level retrieval). MemBridge makes no assumptions about internal architectures—whether vector databases, knowledge graphs, hierarchical recursive summarization, key-value stores, or hybrid pipelines.

---

## Dual-Mode Evaluation & 6-Capability Fusion

MemBridge cleanly separates **Independent Benchmark Evaluation** from **Cross-Benchmark Fusion**:

- **Independent Native Mode** (`reporting/native.py`): Retains all native categories and metrics according to verified upstream scope (for example, LoCoMo categories 1–4 excluding unlabelled adversarial category 5, BEAM 3-tier rubric 0/0.5/1.0, MemBench A/B/C/D `ExactMatch`, LongMemEval including `_abs` abstention & `task_averaged_score`, and HaluMem QA-only streaming). Unmapped questions remain in native reports.
- **6-Capability Fusion Mode** (`configs/suite.yaml` + `reporting/fusion.py`): Explicitly aggregates complete, protocol-compatible runs across all 5 benchmarks, filters to mapped questions, enforces `(benchmark, variant, question_id)` uniqueness and 0..1 scoring, and computes a **pooled per-question micro average** rather than an unweighted average of 5 dataset means. Official aggregation refuses `smoke`, `mock`, truncated subsets, incomplete runs, or mismatched judge/answer/server declarations.

| Capability | What a Correct Answer Requires | Representative Benchmark Tasks |
| :--- | :--- | :--- |
| **Factual Recall** | Accurately recall previously stated explicit facts | LoCoMo single-hop (cat 4); LongMemEval user/assistant facts; BEAM `information_extraction`; MemBench `simple`; HaluMem `Basic Fact Checking` |
| **Multi-Hop Synthesis** | Synthesize and reason over multiple disjoint evidence spans | LoCoMo multi-hop (cat 1); LongMemEval `multi-session`; BEAM `multi_session_reasoning`; MemBench `aggregative`/`comparative`; HaluMem multi-hop |
| **Temporal & Ordering** | Answer using precise dates or relative chronological sequence | LoCoMo temporal (cat 2); LongMemEval `temporal-reasoning`; BEAM `temporal_reasoning` & `event_ordering` |
| **Memory Update** | Answer strictly with the latest valid fact after dynamic updates | State and fact update questions across LongMemEval, BEAM, MemBench, and HaluMem |
| **Refusal & Boundary** | Correctly identify unmentioned topics and politely refuse | LongMemEval `_abs` abstention; BEAM `abstention`; HaluMem `Memory Boundary` |
| **Personalization** | Strictly adhere to previously established user preferences | LongMemEval `single-session-preference`; BEAM `preference_following` |

> **Excluded from 6-Capability Fusion (Preserved in Native Reports)**: LoCoMo category 3 open-domain common-sense questions, BEAM contradiction/instruction/summarization tasks, MemBench `highlevel`/`noisy`/`post_processing`, and HaluMem `Memory Conflict` / `Generalization & Application`.

**Unified Evaluation Judge Matrix**:
MemBridge provides three cohesive evaluators: **Exact String Match (`ExactMatch`)**, **Token-Level Overlap (`F1`)**, and a typed Pydantic dual-schema **`LLMJudge`** (`binary` for binary benchmarks and `rubric` 0/0.5/1.0 for BEAM). When essential context or temporal anchors are missing, the judge outputs `UNDECIDABLE`, excluding it from the scorable mean while tracking `scoring_coverage` and marking the summary `provisional=true`.

---

## Directory Structure & Key Modules

```text
├── configs/
│   ├── application.yaml                # Global shared LLM defaults & base prompt rules
│   ├── suite.yaml                      # Fixed 5-benchmark 6-capability fusion contract
│   └── benchmarks/                     # Per-benchmark profiles (variant, streaming, metrics, prompts)
│       ├── locomo.yaml
│       ├── longmemeval.yaml
│       ├── beam.yaml
│       ├── membench.yaml
│       └── halumem.yaml
├── examples/
│   └── memory_server.py                # Zero-dependency reference HTTP memory server (for connectivity tests)
├── docs/
│   ├── guide/README.md                 # Human-friendly architecture & implementation guides
│   ├── research/benchmark-protocols.md # Upstream source audit & protocol notes
│   └── testing.md                      # Test suite index, fixed smoke fixtures & offline boundaries
├── src/memory_benchmark/               # Core middleware source code
│   ├── benchmark_adapters/             # Native dataset parsers (LoCoMo, LongMemEval, BEAM, MemBench, HaluMem)
│   ├── core/                           # Entities, strict HTTP whitelist (provider_protocol.py), split config
│   ├── fixtures/smoke/                 # Packaged 12-question raw-format smoke fixtures across 5 benchmarks
│   ├── readers/                        # Unified FrameworkAnswerReader + context-limit guard
│   ├── evaluators/                     # ExactMatch, Token F1, dual-schema LLMJudge
│   ├── runners/                        # Incremental JSONL persistence (prediction.py) & offline eval (evaluation.py)
│   ├── reporting/                      # Native benchmark reports (native.py) & fusion aggregator (fusion.py)
│   ├── storage/                        # Atomic JSON/JSONL I/O, SHA-256 verification, RunContext & ExperimentPaths
│   ├── utils/                          # Thread-safe run logger
│   └── __main__.py                     # CLI entrypoints (run, ingest, query, answer, eval, aggregate)
├── tests/                              # Offline contract, concurrency Barrier, smoke & reporting tests
├── pyproject.toml                      # Project metadata & dependencies
├── uv.lock                             # Deterministic dependency lockfile
├── .env.example                        # Environment variable template (API_KEY, BASE_URL, MODEL_NAME)
└── .gitignore                          # Strict allowlist filtering rules
```

### Module Responsibilities

- [`configs/application.yaml`](configs/application.yaml) & [`configs/suite.yaml`](configs/suite.yaml): Hierarchical configuration split across global defaults, [`configs/benchmarks/`](configs/benchmarks/locomo.yaml) profiles, and the fixed 5-benchmark fusion contract.
- [`src/memory_benchmark/benchmark_adapters/`](src/memory_benchmark/benchmark_adapters/): Native data interface. Parses raw datasets into `Conversation -> Session -> Turn`, retains native questions (including unmapped categories), enforces `after_session_id` checks, and strips ground-truth answers from memory ingestion.
- [`src/memory_benchmark/core/`](src/memory_benchmark/core/): Core abstractions. Implements generic `Result[T]` response envelope, strict HTTP whitelist [`HttpMemoryProvider`](src/memory_benchmark/core/provider_protocol.py) with read/write retry separation, and JSON-safe prompt formatting.
- [`src/memory_benchmark/readers/`](src/memory_benchmark/readers/): Unified answer generation. Injects retrieved `formatted_memory` into benchmark prompts with explicit context-overflow errors (`ContextLengthExceededError`).
- [`src/memory_benchmark/evaluators/`](src/memory_benchmark/evaluators/): Standardized evaluation metrics (`ExactMatch`, `F1`, and dual-schema `LLMJudgeEvaluator`).
- [`src/memory_benchmark/runners/`](src/memory_benchmark/runners/): Pipeline orchestrators with per-conversation early persistence, single-conversation failure isolation, static ingest/query verification, and offline re-answering/re-evaluation.
- [`src/memory_benchmark/reporting/`](src/memory_benchmark/reporting/): Generates per-benchmark native reports ([`native.py`](src/memory_benchmark/reporting/native.py)) and cross-suite 6-capability micro-average reports ([`fusion.py`](src/memory_benchmark/reporting/fusion.py)).

For detailed internals and testing boundaries, see [Architecture Guide](docs/guide/README.md), [Protocol Audit](docs/research/benchmark-protocols.md), and [Testing Guide](docs/testing.md).

---

## C/S API Specification & Interface Protocols

The memory server under test (Method Server / Docker container) only needs to expose two standard HTTP POST endpoints, returning standard `Result[T]` JSON envelopes:

### 1. Memory Ingestion (`POST /ingest`)

Delivers memories at the granularity of a **Session** (a single interactive episode containing multiple conversational turns).

- **Request Entity (`IngestRequest`)**:
  - `isolation_key` (`str`, required): Data partition key (`{run_id}_{conversation_id}`). Ensures complete isolation between conversations;
  - `session` (`Session`, required): Current session data payload:
    - `session_id` (`str`): Unique session identifier (together with `isolation_key`, forms the recommended idempotency key `(isolation_key, session_id)`);
    - `session_time` (`str | null`): Session timestamp anchor (e.g., `"2023-05-10 14:30:00"`, or `null`);
    - `turns` (`list[Turn]`): Ordered list of conversational turns:
      - `turn_id` (`str`): Turn identifier;
      - `speaker` (`str`): Speaker identifier. Supports two conventions:
        1. **Standard roles** (LongMemEval / BEAM / HaluMem / MemBench): `"user"` and `"assistant"`;
        2. **Named personas** (LoCoMo): Specific character names (e.g., `"Caroline"`, `"Melanie"`) preserved verbatim;
        *Recommendation*: Memory systems can directly use `speaker` as entity subjects or source tags.
      - `turn_time` (`str | null`): Specific turn timestamp (or `null` when unavailable);
      - `content` (`str`): Utterance text (multimodal image descriptions are standardized as inline text descriptions);

> **Temporal Fallback & Immediate Visibility**:
> When constructing timestamped memories, systems should follow hierarchical inheritance: **Prefer `turn.turn_time`; if `null`, inherit `session.session_time`**. Once `POST /ingest` returns `200 OK`, the ingested session should be immediately retrievable without assuming conversation completion (`is_last_session` is not sent).

**Request JSON Example**:
```json
{
  "isolation_key": "locomo_run1_conv01",
  "session": {
    "session_id": "session_01",
    "session_time": "2023-05-10 14:30:00",
    "turns": [
      {
        "turn_id": "turn_01",
        "speaker": "Alice",
        "content": "Hi Bob, I just moved to Seattle yesterday!",
        "turn_time": "2023-05-10 14:30:05"
      },
      {
        "turn_id": "turn_02",
        "speaker": "Bob",
        "content": "Welcome to Seattle! How do you like the weather?",
        "turn_time": "2023-05-10 14:30:20"
      }
    ]
  }
}
```

- **Response Entity (`Result[None]`)**:
```json
{
  "code": 200,
  "message": "ok",
  "data": null,
  "latency_ms": 15.2
}
```

---

### 2. Memory Retrieval (`POST /retrieve`)

Retrieves relevant memories based on the test query and isolation key. Returns plain text `formatted_memory` without answering the question.

- **Request Entity (`RetrieveRequest`)**:
  - `isolation_key` (`str`, required): Must match the ingestion partition key;
  - `query` (`str`, required): The question text to be answered;
  - `question_time` (`str | null`): Timestamp anchor of the query (assists relative time reasoning).

**Request JSON Example**:
```json
{
  "isolation_key": "locomo_run1_conv01",
  "query": "Where did Alice move recently?",
  "question_time": "2023-05-15"
}
```

- **Response Entity (`Result[RetrievePayload]`)**:
```json
{
  "code": 200,
  "message": "ok",
  "data": {
    "formatted_memory": "Alice moved to Seattle on 2023-05-10."
  },
  "latency_ms": 8.6
}
```

> **Dual Latency Tracking**:
> - `latency_ms` in the response body is optional, representing internal server computation time;
> - MemBridge continuously measures end-to-end network round-trip time (Wall-Clock Latency) on the client side using high-precision `time.perf_counter()`;
> - If the server includes `latency_ms`, MemBridge records it separately from the client round trip. A missing field stays null. A reported `0` stays `0`. Client time is never copied into the server field.

---

## Server-Side Concurrency & Engineering Guidelines

The MemBridge client supports multi-threaded concurrent evaluation via `-w` / `--max-workers` (e.g., `-w 10`). Because client workers concurrently send HTTP requests to the external Memory Server, **the server must implement adequate concurrency controls and data safety guards**:

```mermaid
flowchart LR
    subgraph Client["MemBridge Client (Concurrent Workers)"]
        W1["Worker 1 (Conversation 1)"]
        W2["Worker 2 (Conversation 2)"]
    end
    subgraph Server["External Memory Server"]
        ASGI["ASGI Async Gateway (Uvicorn / Gunicorn)"]
        POOL["DB / Vector Connection Pool"]
        LOCK["Partitioned by isolation_key<br/>(Concurrent conversations, in-order sessions)"]
    end
    W1 -->|"POST /ingest (Key 1)"| ASGI
    W2 -->|"POST /ingest (Key 2)"| ASGI
    ASGI --> POOL
    POOL --> LOCK
```

### 1. In-Order Session Delivery Within Conversations
For a given `isolation_key` (i.e., a single conversation), MemBridge **strictly delivers sessions serially in ascending chronological order**:
- The client only dispatches the next session after receiving a successful `200 OK` response for the previous one;
- Multi-threading (`-w`) **only operates across different conversations**, never within the same conversation, eliminating race conditions or reversed causal timelines.

### 2. Strict Partitioning by `isolation_key`
Concurrent workers schedule independent conversations. Every request sent to the server carries a globally unique `isolation_key` (e.g., `run01_conv_1` and `run01_conv_2`):
- **Server Rule**: Never append memories to global singleton variables. Use `isolation_key` as the partition key, namespace, or collection ID;
- Ensure that concurrent ingest operations for Conversation 1 never leak into Conversation 2.

### 3. Production ASGI Deployment
- Avoid single-process, single-threaded development servers;
- Deploy FastAPI or equivalent frameworks with multi-worker ASGI containers:
  ```bash
  uvicorn server:app --host 0.0.0.0 --port 8002 --workers 4
  ```

### 4. Connection Pool Sizing
- If the server utilizes PostgreSQL, MySQL, Qdrant, or Milvus, ensure the connection pool size (`pool_size` + `max_overflow`) is greater than or equal to the client's `--max-workers`;
- Prevents request timeouts caused by pool exhaustion (`QueuePool limit exceeded`).

### 5. Safe Client Defaults
- **Default Single-Worker Mode**: Omitting `-w` defaults to `--max-workers 1` (serial execution);
- Lightweight, single-threaded, or local file-based memory prototypes run reliably without crashes; scale `-w` only when the server is built for concurrency.

---

## Getting Started

MemBridge and the memory system under test communicate via decoupled HTTP APIs:
The client orchestrates evaluation workloads (Ingest, Retrieve, and Scoring), while the memory system runs as an independent HTTP server.

### 1. Install uv & Initialize Environment

We recommend [uv](https://docs.astral.sh/uv/) for high-speed dependency management:

```bash
# 1. Install uv (if not already installed)
# macOS / Linux:
curl -LsSf https://astral.sh/uv/install.sh | sh
# Or via Homebrew:
# brew install uv

# 2. Sync dependencies into virtual environment
uv sync
```

### 2. Configure Environment Variables

Copy `.env.example` to `.env` to configure LLM parameters for answer generation and evaluation:

```bash
cp .env.example .env
```

Set the required variables in `.env` (compatible with OpenAI `/v1/chat/completions` or any compatible proxy):

```bash
API_KEY=your_api_key_here
BASE_URL=https://api.openai.com/v1
MODEL_NAME=gpt-4o-mini
```

### 3. Benchmark data

Benchmark files are not tracked in this Git repository. Download them into `data/` at the project root.

Dataset repository: [https://huggingface.co/datasets/BuptZZP/agentmemorybench-data](https://huggingface.co/datasets/BuptZZP/agentmemorybench-data)

Log in to Hugging Face (acceptance of dataset terms is automatic with no manual wait):

```bash
pip install -U huggingface_hub
hf auth login
```

#### Download Options

- **Option A: Fast on-demand download for specific benchmarks (Recommended)**:
  Download only what you need without pulling the full ~5.6 GB repository:
  ```bash
  # LoCoMo only (~2.7 MB, instant download, ideal for smoke tests)
  hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "locomo/**" --local-dir data

  # MemBench only (~625 MB, 0-10k & 100k trajectories)
  hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "membench/**" --local-dir data

  # HaluMem only (~134 MB)
  hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "halumem/**" --local-dir data

  # LongMemEval (~2.8 GB) or BEAM (~1.2 GB)
  hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "longmemeval/**" --local-dir data
  hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "BEAM/**" --local-dir data
  ```

- **Option B: Full dataset download (~5.6 GB total)**:
  ```bash
  hf download BuptZZP/agentmemorybench-data --repo-type dataset --local-dir data
  ```

Run commands from the project root, or pass `--project-root`. Adapters read these paths:

```text
data/locomo/locomo10.json
data/longmemeval/longmemeval_s_cleaned.json
data/longmemeval/longmemeval_m_cleaned.json
data/halumem/HaluMem-Medium.jsonl
data/halumem/HaluMem-Long.jsonl
data/BEAM/beam_dataset/100K
data/BEAM/beam_dataset/500K
data/BEAM/beam_dataset/1M
data/BEAM/beam_10M_dataset/10M
data/membench/Membenchdata/data2test/0-10k/
data/membench/Membenchdata/data2test/100k/
```

All five primary benchmarks (`locomo`, `longmemeval`, `membench`, `halumem`, `BEAM`) are hosted in the dataset repository. Integrity checksums can be verified via `cd data && shasum -a 256 -c checksums.sha256`. Do not commit `data/` to Git. Each upstream dataset keeps its original license.

---

### 4. Running Evaluations

#### ⚡ 30-Second Quickstart (Try MemBridge with Built-in Reference Server)

You don't need any complex external framework or Docker setup to see MemBridge in action. Launch the zero-dependency reference memory server and run an instant evaluation:

```bash
# Terminal 1: Start the reference memory server (pure standard library, 0 dependencies)
python examples/memory_server.py --port 8000

# Terminal 2: Run the curated 5-benchmark 12-question smoke test (requires API_KEY in .env)
uv run membridge run -b all --smoke --server-url http://127.0.0.1:8000
```

#### Option A: One-Click Fast Smoke Test (Curated 12-Question Suite)

After starting your Memory Server and setting `.env`, run the curated smoke fixtures across LoCoMo (2 Qs), LongMemEval (5 Qs), BEAM (2 Qs), MemBench (1 Q), and HaluMem (2 Qs):

```bash
uv run membridge run -b all --smoke --server-url http://127.0.0.1:8002 -w 2
```

> **What `--smoke` does**: Uses the packaged raw-format fixtures under [`src/memory_benchmark/fixtures/smoke/`](src/memory_benchmark/fixtures/smoke/data/locomo/locomo10.json) (~12 questions, 14 ingest calls, 12 Answer calls, 11 Judge calls + 1 EM under default metrics). Smoke runs use dedicated `smoke_*` run IDs and are marked `formal_eligible=false` so they never mix into formal fused scores.

#### Option B: Full Production Evaluation (Single Benchmark or Full Suite)

Specify your server endpoint and self-declared system metadata via `--server-method` / `--server-version`:

```bash
# Single benchmark with native metrics from configs/benchmarks/locomo.yaml
uv run membridge run \
  -b locomo \
  --server-url http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0

# Or run all 5 suite benchmarks sequentially and produce the fused 6-capability report
uv run membridge run \
  -b all \
  --server-url http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0 \
  -w 4
```

#### Option C: Decoupled Multi-Phase Execution & Offline Reuse

When ingestion is expensive, or when iterating on Answer prompts/models or Judge scoring offline (note: `halumem` is streaming and rejects split `ingest`/`query`, though offline `answer`/`eval` still work):

```bash
# Phase 1: Ingest static dialogue sessions into the memory server (no answering LLM calls)
uv run membridge ingest -b locomo --run-id exp_locomo_01 --server-url http://127.0.0.1:8002

# Phase 2: Retrieve with the same --run-id (verifies completed ingest + matching dataset first)
uv run membridge query -b locomo --run-id exp_locomo_01 --server-url http://127.0.0.1:8002

# Optional Offline Re-Answer: Reuse saved formatted_memory without touching Memory Server
uv run membridge answer --run-dir outputs/exp_locomo_01

# Phase 3: Evaluate predictions offline and build native report
uv run membridge eval --run-dir outputs/exp_locomo_01 --metrics f1,llm_judge

# Fusion Aggregation: Combine 5 explicit complete benchmark runs under the same shared protocol
uv run membridge aggregate \
  --runs outputs/run_locomo outputs/run_longmemeval outputs/run_beam outputs/run_membench outputs/run_halumem \
  --output outputs/fusion_report.json
```

---

## CLI Reference

MemBridge employs a **subcommand pipeline architecture**, keeping parameters and phase responsibilities decoupled:

| Subcommand | Core Responsibility | Accesses Memory Server? |
| :--- | :--- | :--- |
| `run` *(default)* | End-to-end single benchmark or `-b all` full suite (`Ingest` $\rightarrow$ `Retrieve/Answer` $\rightarrow$ `Evaluate`) | Yes |
| `ingest` | Phase 1: Ingest static session history (`locomo`, `longmemeval`, `beam`, `membench` only; streaming rejected) | Yes |
| `query` | Phase 2: Verify prior `ingest` state and retrieve + answer static benchmarks | Yes |
| `answer` | Offline re-answering using saved `formatted_memory` from `answer_prompts.prediction.jsonl` | No |
| `eval` | Phase 3: Offline scoring (`summary.<metric>.json` + `native_report.<metric>.json`) tracking actual Judge config | No |
| `aggregate` | Verify compatibility & coverage across explicit `--runs` and output 6-capability pooled micro-average report | No |

### 1. Global, Connection & Data Options

| Option | Short | Default | Choices / Example | Description |
| :--- | :--- | :--- | :--- | :--- |
| `--benchmark` | `-b` | `locomo` | `locomo`, `longmemeval`, `halumem`, `beam`, `membench`, `all` (`run`) | Target benchmark or `all` for full 5-benchmark suite. |
| `--variant` | `-V` | Profile default | e.g., `s_cleaned`, `100k`, `0_10k`, `medium` | Dataset variant for single-benchmark commands. |
| `--smoke` | - | `False` | Flag | Run curated packaged 5-benchmark raw smoke fixtures (`formal_eligible=false`). |
| `--server-url` | `-u` | `http://127.0.0.1:8002` | `http://127.0.0.1:8002` | HTTP base URL of the Memory Server under test. |
| `--server-method` | - | `undeclared` | String (e.g., `mem0`) | Caller-declared Memory Server name saved in `manifest.json` for compatibility checks. |
| `--server-version` | - | `undeclared` | String (e.g., `v1.2`) | Caller-declared Memory Server version/config id saved in `manifest.json`. |
| `--max-workers` | `-w` | `1` | Integer (e.g., `4`, `10`) | Concurrent conversation workers; outputs are persisted incrementally and merged deterministically. |
| `--run-id` | - | Auto-generated unique id | String (e.g., `exp_locomo_01`) | Experiment id under `outputs/{run_id}/`. Occupied directories are refused (except `query` verifying prior `ingest`). |
| `--timeout-seconds` | - | `1800` | Positive number | HTTP read timeout for ingest and retrieve. |
| `--print-config` | - | `False` | Flag | Print effective API-key-redacted config snapshot as JSON and exit. |
| `--project-root` | - | `.` | Path string | Root directory path of the project. |

### 2. Metrics, Answer, Eval & Aggregate Options

| Option | Short | Scope | Default | Description |
| :--- | :--- | :--- | :--- | :--- |
| `--metrics` | - | `run`, `eval` | Profile `default_metrics` | Comma-separated metrics (`f1`, `exact_match`, `llm_judge`). |
| `--mock-llm` | - | `run`, `query`, `answer` | `False` | Deterministic fake Answer client (`is_mock=true`; excluded from formal aggregation). |
| `--run-dir` | - | `answer`, `eval` | **Required** | Target run directory under `outputs/` (or explicit path). |
| `--runs` | - | `aggregate` | **Required** | Explicit list of 5 completed single-benchmark run directories. |
| `--diagnostic` | - | `aggregate` | `False` | Allow non-formal diagnostic output (`provisional=true`) when runs are incomplete/mock/smoke/incompatible. |
| `--output` | - | `aggregate` | `None` | Optional JSON file path to write the fusion report. |

---

## Cookbook & Common Scenarios

#### Scenario 1: Curated 5-Benchmark Real-HTTP Smoke Test
```bash
uv run membridge run -b all --smoke --server-url http://127.0.0.1:8002 -w 2
```

#### Scenario 2: Inspect Effective Config Snapshot (API Keys Redacted)
```bash
uv run membridge run -b beam --print-config
```

#### Scenario 3: High-Concurrency Full Single-Benchmark Evaluation
```bash
uv run membridge run \
  -b locomo \
  --server-url http://127.0.0.1:8002 \
  --server-method my-memory --server-version v1.0 \
  -w 10
```

#### Scenario 4: Offline Re-Answer & Re-Evaluation (Zero Memory Server Cost)
```bash
uv run membridge answer --run-dir outputs/locomo_http
uv run membridge eval --run-dir outputs/locomo_http --metrics f1,llm_judge
```

#### Scenario 5: Aggregate 5 Explicit Complete Runs into Unified 6-Capability Micro-Average
```bash
uv run membridge aggregate \
  --runs outputs/r_locomo outputs/r_longmemeval outputs/r_beam outputs/r_membench outputs/r_halumem \
  --output outputs/suite_fusion.json
```
