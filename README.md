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

- **Independent Native Mode** (`reporting/native.py`): Retains all official benchmark categories and metrics per verified upstream scope (LoCoMo categories 1–4 excluding adversarial category 5; BEAM per-rubric 0/0.5/1.0 judging plus separate `event_ordering` alignment/Kendall `tau_norm` metrics; MemBench 11-category `ExactMatch`; LongMemEval including `_abs` abstention, `task_averaged_score`, and `abstention_accuracy`; HaluMem QA-only streaming). **Independent native reports do not output 6-capability breakdowns or scores**—they report native categories, official metrics, and black-box efficiency only (per-question `capability` tags remain recorded in `public_questions.jsonl` and `answer_scores.<metric>.jsonl`).
- **6-Capability Fusion Mode** (`configs/suite.yaml` + `reporting/fusion.py`): Explicitly aggregates complete, protocol-compatible runs across all 5 suite benchmarks (**9,307** native / **5,776** mapped questions in default `configs/suite.yaml`), filters to mapped questions (1 vote per question, keeping BEAM question-level mean weight equal), enforces artifact/ID/SHA-256 integrity and `0..1` scale, and computes a **pooled per-question micro average**. Formal aggregation rejects `smoke`, `mock`, truncated subsets, `undeclared` server metadata, stale disk prediction hashes, incomplete runs, or mismatched Answer/Judge/server configurations.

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
MemBridge provides three cohesive evaluators: **Exact String Match (`ExactMatch`)**, **Token-Level Overlap (`F1`)**, and a typed Pydantic dual-schema **`LLMJudge`** (`binary` for LoCoMo/LongMemEval/HaluMem, and `rubric` with per-rubric averaging 0/0.5/1.0 plus separate `event_ordering` alignment/Kendall $\tau_{\text{norm}}$ metrics for BEAM). When essential context or temporal anchors are missing, the judge outputs `UNDECIDABLE`, excluding it from the scorable mean while tracking `scoring_coverage` and marking the summary `provisional=true`.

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

### 1. Install `uv` & Sync Dependencies

```bash
# Install uv if needed (macOS / Linux)
curl -LsSf https://astral.sh/uv/install.sh | sh

# Runtime dependencies (includes `datasets` for BEAM Arrow datasets)
uv sync

# Or include pytest/dev tools for running offline automated tests
uv sync --group dev
```

### 2. Configure `.env` & Verify Redacted Config

Copy `.env.example` to `.env` and fill in your OpenAI-compatible Chat Completions endpoint (`API_KEY` is read from `.env` or environment variables and is never written into `manifest.json`, summaries, or logs):

```bash
cp .env.example .env
```

```bash
API_KEY=your_api_key_here
BASE_URL=https://api.openai.com/v1
MODEL_NAME=gpt-4o-mini
# Optional role-specific overrides (ANSWER_MODEL / JUDGE_MODEL, etc.)
# Optional bearer token if your Memory Server checks Authorization headers:
# MEMORY_SERVER_TOKEN=
```

Verify effective resolved config (with `api_key` redacted as `***REDACTED***`) without sending any network request:

```bash
uv run membridge run -b beam --print-config
```

### 3. Benchmark Data (For Full Runs)

Benchmark datasets are excluded from Git and placed under `data/`. (If you only want to run the built-in `--smoke` connectivity check first, you can skip downloading `data/`.)

Dataset repository: [https://huggingface.co/datasets/BuptZZP/agentmemorybench-data](https://huggingface.co/datasets/BuptZZP/agentmemorybench-data)

```bash
pip install -U huggingface_hub
hf auth login

# Option A: Download specific benchmarks on demand
hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "locomo/**" --local-dir data
hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "longmemeval/**" --local-dir data
hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "BEAM/**" --local-dir data
hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "membench/**" --local-dir data
hf download BuptZZP/agentmemorybench-data --repo-type dataset --include "halumem/**" --local-dir data

# Option B: Full suite download (~5.6 GB)
# hf download BuptZZP/agentmemorybench-data --repo-type dataset --local-dir data
```

Run commands from the project root (or pass `--project-root`). Adapters read:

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

Verify checksums via `cd data && shasum -a 256 -c checksums.sha256`. Do not commit `data/` to Git. Each upstream dataset retains its original license.

---

### 4. Output Directory Layout (`outputs/<run_id>/`)

Every run isolates outputs inside its own `outputs/<run_id>/` directory. Occupying an existing directory with `run` or `ingest` is **refused** to prevent overwriting prior results (only `query` reuses an existing `ingest` directory):

```text
outputs/<run_id>/
├── manifest.json                         # Dataset/question SHA-256, stage snapshots, redacted protocol
├── checkpoints/
│   └── conversation_status.json          # Per-conversation completion/failure state
├── artifacts/
│   ├── public_questions.jsonl            # Method-visible questions + category + capability tags
│   ├── evaluator_private_labels.jsonl    # Private gold answers, BEAM rubrics, HaluMem key points
│   ├── answer_prompts.prediction.jsonl   # Saved formatted_memory & exact rendered Answer prompts
│   ├── method_predictions.jsonl          # Generated answers & answer_llm_usage token stats
│   └── answer_scores.<metric>.jsonl      # Per-question score, verdict, rubric_results, event_ordering_metrics
├── summaries/
│   ├── summary.json                      # Black-box ingest/retrieve latency & context token stats
│   ├── summary.<metric>.json             # Primary metric summary, native category breakdown, prediction SHA-256
│   └── native_report.<metric>.json       # Independent native report (no 6-capability summary breakdown)
└── logs/
    └── events.jsonl                      # Desensitized event log & failure trace
```

When running `-b all`, MemBridge creates one child directory per suite benchmark (`outputs/<suite_run_id>__<benchmark>/`) plus the suite fusion report `outputs/<suite_run_id>_aggregate.json`.

---

### 5. Scenario-Based Usage Workflows

#### Scenario 1: Curated 5-Benchmark Smoke Test (Connectivity & Protocol Check)

- **Prerequisites**: Running Memory Server implementing `/ingest` and `/retrieve` (below uses the zero-dependency [`examples/memory_server.py`](examples/memory_server.py)), plus valid LLM credentials in `.env`.
- **Expected External Calls**: Uses [`src/memory_benchmark/fixtures/smoke/`](src/memory_benchmark/fixtures/smoke/data/locomo/locomo10.json) across 10 conversations / 12 questions (`14` `/ingest` + `12` `/retrieve` + `12` Answer LLM + `13` JSON Judge calls [LoCoMo uses `f1,llm_judge`; MemBench uses `exact_match`; BEAM has 4 per-rubric items] + up to `2 * answer_lines` plain-text `event_ordering` alignment LLM calls).
- **Important**: Smoke results set `is_smoke=true` and `formal_eligible=false` and cannot enter formal `aggregate`. Also note [`examples/memory_server.py`](examples/memory_server.py) stores memories in RAM only (not persisted across server restarts).

```bash
# Terminal 1: Start the dependency-free reference Memory Server
uv run python examples/memory_server.py --port 8000

# Terminal 2: Run curated 5-benchmark smoke suite (w=2 concurrent conversations)
uv run membridge run \
  -b all \
  --smoke \
  -u http://127.0.0.1:8000 \
  --server-method reference-echo --server-version demo-v1 \
  -w 2 \
  --run-id smoke_demo_01
```

Inspect outputs at `outputs/smoke_demo_01__locomo/summaries/native_report.f1.json` (and `__longmemeval`, `__beam`, `__membench`, `__halumem`) and `outputs/smoke_demo_01_aggregate.json`.

#### Scenario 2: Formal Single-Benchmark Evaluation

- **Prerequisites**: Target dataset downloaded in `data/`; production Memory Server running; non-`undeclared` `--server-method` and `--server-version` provided (mandatory if the run will later enter formal `aggregate`).
- **Concurrency Note**: Increasing `-w` improves wall-clock speed across conversations, but concurrent server contention alters measured `ingest_latency_ms` / `retrieve_latency_ms`.

```bash
uv run membridge run \
  -b locomo \
  -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0 \
  -w 4 \
  --run-id mymem_locomo_v1
```

#### Scenario 3: Full 5-Benchmark Suite (`run -b all`)

- **Behavior**: Runs `locomo`, `longmemeval`, `beam`, `membench`, and `halumem` sequentially from [`configs/suite.yaml`](configs/suite.yaml) (never skips or reuses unrelated historical directories) and automatically generates `outputs/<run_id>_aggregate.json`.
- **Cost Warning**: Full suite covers **9,307** native questions (**5,776** mapped into 6-capability fusion) using real Answer and Judge LLMs; validate connectivity with `--smoke` first.

```bash
uv run membridge run \
  -b all \
  -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0 \
  -w 4 \
  --run-id mymem_suite_v1
```

#### Scenario 4: Staged `ingest` -> `query` -> `eval` (Static Benchmarks Only)

Useful when session ingestion is expensive and you want to separate ingestion (`ingest`), retrieval + answering (`query`), and Judge scoring (`eval`):

- **Supported Benchmarks**: Static benchmarks (`locomo`, `longmemeval`, `beam`, `membench`) ONLY.
- **Streaming Exception (`halumem`)**: `halumem` requires strict interleaved `ingest -> retrieve` causality per `after_session_id` and **rejects `ingest` and `query`** before launch; use `membridge run -b halumem ...`.
- **Responsibility Boundary**: MemBridge verifies local `manifest.json`, `checkpoints/conversation_status.json`, `provider_method`, `dataset_sha256` (Session/Turn contents + timestamps + Question/options), and `question_set_sha256`. **Persisting and keeping the remote Memory Server state alive between `ingest` and `query` is the user/server's responsibility** (MemBridge does not probe or auto-recover server state).
- **Declaration Inheritance & URL Warning**: If `query` omits `--server-method` / `--server-version`, it inherits the `ingest` declaration automatically; passing a conflicting explicit declaration raises `ConfigurationError`. If `--server-url` differs from `ingest`, `query` emits a warning to `stderr` without blocking.

```bash
# Stage 1: Ingest static conversation history (0 Answer / 0 Judge LLM calls)
uv run membridge ingest \
  -b beam \
  -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0 \
  -w 4 \
  --run-id mymem_beam_staged

# Stage 2: Query persisted Memory Server & generate answers (reuses same --run-id; inherits declarations)
uv run membridge query \
  -b beam \
  -u http://127.0.0.1:8002 \
  -w 4 \
  --run-id mymem_beam_staged

# Stage 3: Score offline & produce native report (0 Memory Server calls)
uv run membridge eval \
  --run-dir outputs/mymem_beam_staged \
  -w 4
```

#### Scenario 5: Offline Re-Answer (`answer`) & Offline Re-Evaluation (`eval`)

Re-run Answer LLM prompts/models or re-score predictions with **zero Memory Server calls** (works for both static runs and finished `halumem` runs). `eval` records the actual Judge config & current `prediction_file_sha256`; if you re-run `answer`, old scores become stale until you re-run `eval`:

```bash
# Re-generate answers offline from saved formatted_memory in artifacts/answer_prompts.prediction.jsonl
uv run membridge answer --run-dir outputs/mymem_beam_staged -w 4

# Re-evaluate updated method_predictions.jsonl against private gold labels
uv run membridge eval --run-dir outputs/mymem_beam_staged --metrics llm_judge -w 4
```

#### Scenario 6: Explicit Cross-Suite Aggregation (`aggregate` vs `--diagnostic`)

Combine 5 explicitly chosen runs into a unified 6-capability pooled micro-average report:

- **Formal Mode** (default): Requires all 5 [`configs/suite.yaml`](configs/suite.yaml) benchmarks (`locomo` 1540/1444, `longmemeval` 500/500, `beam` 400/280, `membench` 3400/1600, `halumem` 3467/1952), complete artifacts with unique matching IDs, verified `question_set_sha256` from `public_questions.jsonl`, fresh disk `file_sha256(method_predictions.jsonl)`, zero missing/`UNDECIDABLE`/`JUDGE_ERROR` items, non-`undeclared` `--server-method`/`--server-version`, and identical Answer/Judge/server semantic configuration.
- **Diagnostic Mode (`--diagnostic`)**: Inspects partial/smoke/mock/single-benchmark runs with `formal_eligible=false`, `provisional=true`, and explicit `diagnostic_reasons`.

```bash
# Formal 6-capability pooled micro-average fusion report
uv run membridge aggregate \
  --runs outputs/mymem_locomo outputs/mymem_longmemeval outputs/mymem_beam outputs/mymem_membench outputs/mymem_halumem \
  --output outputs/mymem_formal_fusion.json

# Diagnostic inspection of smoke or partial runs
uv run membridge aggregate \
  --runs outputs/smoke_demo_01__locomo outputs/smoke_demo_01__beam \
  --diagnostic \
  --output outputs/smoke_diagnostic.json
```

#### Scenario 7: Hidden Debug / Subset Options (Diagnostic Sanity Checks Only)

For local debugging on truncated real data, MemBridge provides hidden CLI flags (`argparse.SUPPRESS`): `-c` / `--max-conversations`, `-q` / `--max-questions` (alias `--max-questions-per-conversation`), `--max-sessions` (alias `--max-sessions-per-conversation`), and `--max-turns` (alias `--max-turns-per-session`). Any truncated run records `dataset_was_truncated: true` and `formal_eligible: false`, and is **rejected by formal `aggregate`**.

```bash
# Local zero-API sanity check on 1 LoCoMo conversation (diagnostic only)
uv run membridge run \
  -b locomo \
  -c 1 -q 2 \
  -u http://127.0.0.1:8000 \
  --mock-llm \
  --metrics f1 \
  --run-id debug_subset_01
```

---

## CLI Reference

| Subcommand | Core Responsibility | Accesses Memory Server? |
| :--- | :--- | :--- |
| `run` *(default)* | End-to-end single benchmark or `-b all` full suite (`Ingest` -> `Retrieve/Answer` -> `Evaluate`) | Yes |
| `ingest` | Phase 1: Ingest static session history (`locomo`, `longmemeval`, `beam`, `membench` only; `halumem` rejected) | Yes |
| `query` | Phase 2: Verify prior `ingest` artifacts/hashes and retrieve + answer static benchmarks | Yes |
| `answer` | Offline re-answering using saved `formatted_memory` in `answer_prompts.prediction.jsonl` | No |
| `eval` | Phase 3: Offline scoring (`summary.<metric>.json` + `native_report.<metric>.json`) tracking actual Judge protocol | No |
| `aggregate` | Verify integrity & protocol compatibility across explicit `--runs` and output 6-capability micro-average report | No |

### 1. Global, Connection & Data Options

| Option | Short | Default | Choices / Example | Description |
| :--- | :--- | :--- | :--- | :--- |
| `--benchmark` | `-b` | `locomo` | `locomo`, `longmemeval`, `halumem`, `beam`, `membench`, `all` (`run`) | Target benchmark or `all` for full 5-benchmark suite. |
| `--variant` | `-V` | Profile default | `locomo10`, `s_cleaned`, `100k`, `0_10k`, `medium` | Dataset variant for single-benchmark commands (cannot combine with `-b all`). |
| `--smoke` | - | `False` | Flag | Run curated packaged 5-benchmark raw smoke fixtures (`formal_eligible=false`). |
| `--server-url` | `-u` | `http://127.0.0.1:8002` | `http://127.0.0.1:8002` | HTTP base URL of the Memory Server under test (`query` warns on `stderr` if changed). |
| `--server-method` | - | `None` (`undeclared` on `run`/`ingest`; inherited on `query`) | String (e.g., `mem0`) | Caller-declared Memory Server name saved in `manifest.json` (formal `aggregate` rejects `undeclared`). |
| `--server-version` | - | `None` (`undeclared` on `run`/`ingest`; inherited on `query`) | String (e.g., `v1.2`) | Caller-declared Memory Server version/config id saved in `manifest.json` (formal `aggregate` rejects `undeclared`). |
| `--max-workers` | `-w` | `1` | Integer (e.g., `4`, `10`) | Concurrent conversation workers; outputs are persisted per conversation and sorted deterministically. |
| `--run-id` | - | Auto-generated unique id | String (e.g., `exp_locomo_01`) | Experiment id under `outputs/{run_id}/`. Occupied directories fail (`query` requires existing `ingest` `--run-id`). |
| `--timeout-seconds` | - | `1800` | Positive float | HTTP read timeout for `/ingest` and `/retrieve`. |
| `--print-config` | - | `False` | Flag | Print effective API-key-redacted config snapshot as JSON and exit. |
| `--project-root` | - | `.` | Path string | Root directory path of the project. |

### 2. Metrics, Offline Reuse & Aggregate Options

| Option | Scope | Default | Description |
| :--- | :--- | :--- | :--- |
| `--metrics` | `run`, `eval` | Profile `default_metrics` | Comma-separated metrics (`f1`, `exact_match`, `llm_judge`). |
| `--mock-llm` | `run`, `query`, `answer` | `False` | Deterministic offline `FakeAnswerLLMClient` (`is_mock=true`; excluded from formal `aggregate`). |
| `--run-dir` | `answer`, `eval` | **Required** | Target run directory under `outputs/` (or explicit path). |
| `--runs` | `aggregate` | **Required** | Explicit list of run directories to validate and aggregate. |
| `--diagnostic` | `aggregate` | `False` | Allow non-formal diagnostic report (`provisional=true`) for incomplete/mock/smoke/subset runs. |
| `--output` | `aggregate` | `None` | Optional JSON file path to write the fusion report. |
| `-c`, `-q`, `--max-sessions`, `--max-turns` *(hidden debug flags)* | `run`, `ingest`, `query` | `None` | Truncate dataset for diagnostic sanity checks (`dataset_was_truncated=true`; rejected by formal `aggregate`). |
