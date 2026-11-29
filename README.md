# MemBridge

**A unified evaluation framework for long-term memory systems in AI agents.**

English | [简体中文](README_zh.md)

MemBridge evaluates different memory systems using the same benchmark data, answer model, prompts, and scoring rules, making it easier to compare memory capabilities and runtime efficiency.

A memory system only needs to expose two HTTP endpoints for ingestion and retrieval. MemBridge handles dataset loading, request scheduling, answer generation, scoring, and reporting.

- Five benchmarks: LoCoMo, LongMemEval, BEAM, MemBench, and HaluMem.
- Individual benchmark reports and a six-capability cross-benchmark report.
- Conversation-level concurrency, staged execution, offline re-answering and re-scoring.
- A built-in 12-question smoke test that requires no full dataset download.

## How it works

```mermaid
flowchart LR
    D[Benchmark data] --> M[MemBridge]
    M -->|POST /ingest| S[Memory Server]
    M -->|POST /retrieve| S
    S -->|formatted_memory| M
    M --> A[Answer LLM]
    A --> M
    M --> J[Evaluator / Judge LLM]
    J --> R[Reports]
```

The memory service receives conversation history and retrieval queries, not gold answers. The answer model uses retrieved memory to answer the question; the evaluator compares that answer with the reference. Benchmarks may use different scoring protocols, but comparisons within a benchmark should use the same configuration.

## Supported benchmarks

| Benchmark | Default variant | Questions | Fusion questions | Scoring |
|---|---|---:|---:|---|
| LoCoMo | `locomo10` | 1,540 | 1,444 | Community semantic judge, token F1 |
| LongMemEval | `s_cleaned` | 500 | 500 | LLM judge, including abstention |
| BEAM | `100k` | 400 | 280 | Per-rubric scoring; separate event-ordering metrics |
| MemBench | `0_10k` | 3,400 | 1,600 | Exact match |
| HaluMem | `medium` | 3,467 | 1,952 | Streaming QA with an LLM judge |
| Total | | 9,307 | 5,776 | |

Individual evaluations retain the native question categories within the selected scope. LoCoMo uses a community judging protocol (excluding category 5, which lacks reference answers) and bag-of-words token F1. HaluMem covers question answering only, not its separate extraction, updating, or conflict-detection tasks. BEAM averages per-rubric scores and reports event-ordering metrics separately. See [benchmark protocols](docs/research/benchmark-protocols.md) for upstream references, implementation differences, and scope.

## Quick start

Requires Python 3.11+, [uv](https://docs.astral.sh/uv/), and an OpenAI-compatible Chat Completions endpoint.

### 1. Clone and install

```bash
git clone https://github.com/zzp-elio/MemBridge.git
cd MemBridge
uv sync
```

### 2. Configure the models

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

### 3. Run the smoke test

This example uses the bundled in-memory reference server and requires no benchmark downloads. The reference server is for checking the interface and pipeline; its data is lost on restart. The smoke test calls the configured answer and judge models and may incur API charges.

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

The default five-benchmark smoke test performs 14 ingestion requests, 12 retrieval requests, 12 answer calls, 13 JSON judge calls, plus BEAM event-alignment calls (excluding server-internal calls and retries). Results are saved under `outputs/smoke_demo_01__<benchmark>/` and `outputs/smoke_demo_01_aggregate.json`. Smoke results are diagnostic, not formal scores.

## Connect your memory system

The memory server under test (Method Server / Docker container) only needs to expose two standard HTTP POST endpoints, returning standard `Result[T]` JSON envelopes:

### 1. Memory Ingestion (`POST /ingest`)

Delivers memories at the granularity of a **Session** (a single interactive episode containing multiple conversational turns).

- **Request Entity (`IngestRequest`)**:
  - `isolation_key` (`str`, required): Data partition key (`{run_id}_{conversation_id}`). Use this key to isolate conversations;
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
> Prefer `turn.turn_time`; if it is `null`, use `session.session_time`. A successful `/ingest` response means the ingested information must be available to subsequent retrieval requests.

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

### Concurrency and persistence

- Sessions within an `isolation_key` are ingested sequentially in their original order. HaluMem retrieves at the corresponding session boundary; the server must not expose future information.
- `-w` / `--max-workers` controls concurrency across conversations (default: 1). Increase it only if the server supports concurrent requests; concurrency may affect latency and throughput.
- Isolate storage by `isolation_key` and make repeated submissions of the same session idempotent.
- Multi-process services must share consistent memory storage. The server's web framework, storage backend, and connection pool are implementation choices.
- For staged execution, the integrator is responsible for preserving ingested memory.

See [examples/memory_server.py](examples/memory_server.py) (minimal in-memory protocol stub) and [integrations/mem0/README.md](integrations/mem0/README.md) (Mem0 OSS 2.0.4 + Qdrant standalone Docker reference integration; verified end-to-end on the 5-benchmark 12-question `--smoke` suite at `w=2` with `gpt-4o-mini` and `text-embedding-3-small` for pipeline connectivity only, not full-suite benchmark accuracy), plus the [pipeline guide](docs/guide/pipeline-and-concurrency.md).

## Download benchmark data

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

## Usage workflows

### Run one benchmark

- **Prerequisites**: Download the target dataset to `data/` and start your memory server. Provide `--server-method` and `--server-version` if you intend to use the result for formal aggregation.
- **Concurrency and reruns**: Choose `-w` according to server capacity; more workers may improve throughput but also affect latency. Use a new `--run-id` for a new run, or use offline `answer` / `eval`.

```bash
uv run membridge run \
  -b locomo \
  -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0 \
  -w 4 \
  --run-id mymem_locomo_v1
```

### Run the full suite

- **Behavior**: Runs `locomo`, `longmemeval`, `beam`, `membench`, and `halumem` sequentially from [`configs/suite.yaml`](configs/suite.yaml) (starts a new evaluation) and automatically generates `outputs/<run_id>_aggregate.json`.
- **Cost Warning**: Full suite covers **9,307** native questions (**5,776** mapped into 6-capability fusion) using real Answer and Judge LLMs; validate connectivity with `--smoke` first.

```bash
uv run membridge run \
  -b all \
  -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0 \
  -w 4 \
  --run-id mymem_suite_v1
```

### Run in stages

Useful when session ingestion is expensive and you want to separate ingestion (`ingest`), retrieval + answering (`query`), and Judge scoring (`eval`):

- **Supported Benchmarks**: Static benchmarks (`locomo`, `longmemeval`, `beam`, `membench`) ONLY.
- **Streaming Exception (`halumem`)**: `halumem` requires strict interleaved `ingest -> retrieve` causality per `after_session_id` and **rejects `ingest` and `query`** before launch; use `membridge run -b halumem ...`.
- **Reuse requirements**: use the same run ID and dataset, complete ingestion, and preserve the corresponding memory state. MemBridge checks local experiment records; the integrator maintains server state.
- **Explicit static `ingest --resume`**: Supported ONLY for **incomplete** standalone static `ingest` runs (completed `ingest`, directories with `query`/`answer`/`eval` stages, non-`ingest` runs such as `run`/`smoke`, and streaming `halumem` are rejected). You must supply the original `--run-id` and ensure the server implements persistent `(isolation_key, session_id)` idempotency and retains prior memory state + completion records. MemBridge replays all sessions from the beginning in original order so the server skips already processed batches. Note: memory storage and idempotency records are typically non-atomic across stores, so partial side effects on failed batches are not guaranteed rolled back—use a new `--run-id` or reset server state if unsafe to replay. Resumed ingest latencies include duplicate-skip responses and should not be treated as cold-start ingest throughput.
- **Declaration Inheritance & URL Warning**: If `query` or `ingest --resume` omits `--server-method` / `--server-version`, it inherits the prior `ingest` declaration automatically; conflicting explicit declarations raise `ConfigurationError`. If `--server-url` differs from `ingest`, a warning is emitted to `stderr` so you can verify remote state consistency.

```bash
# Stage 1: Ingest static conversation history (0 Answer / 0 Judge LLM calls)
uv run membridge ingest \
  -b beam \
  -u http://127.0.0.1:8002 \
  --server-method my-mem --server-version v1.0 \
  -w 4 \
  --run-id mymem_beam_staged

# Optional replay if Stage 1 failed partway and the server supports persistent (isolation_key, session_id) idempotency:
uv run membridge ingest \
  --resume \
  -b beam \
  -u http://127.0.0.1:8002 \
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

### Re-answer or re-score offline

Re-run Answer LLM prompts/models or re-score predictions with **zero Memory Server calls** (works for both static runs and finished `halumem` runs). `eval` records the actual Judge config & current `prediction_file_sha256`; if you re-run `answer`, old scores become stale until you re-run `eval`:

```bash
# Re-generate answers offline from saved formatted_memory in artifacts/answer_prompts.prediction.jsonl
uv run membridge answer --run-dir outputs/mymem_beam_staged -w 4

# Re-evaluate updated method_predictions.jsonl against private gold labels
uv run membridge eval --run-dir outputs/mymem_beam_staged --metrics llm_judge -w 4
```

### Aggregate existing runs

Supply five completed run directories (replace the example paths below with your actual directories). Aggregation reads local results without calling the memory server or models.

- **Formal mode** (default): provide five complete runs matching the variants, question sets, and scoring protocols in `configs/suite.yaml`. Runs must use consistent memory-system declarations and compatible model settings, with complete scores for current predictions. Smoke, mock, and subset runs are not eligible.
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

### Debug with a small subset

Use these options to limit the dataset for local debugging: `-c` / `--max-conversations`, `-q` / `--max-questions` (alias `--max-questions-per-conversation`), `--max-sessions` (alias `--max-sessions-per-conversation`), and `--max-turns` (alias `--max-turns-per-session`). Any truncated run records `dataset_was_truncated: true` and `formal_eligible: false`, and is **rejected by formal `aggregate`**.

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

## Understanding reports

Individual reports group scores by native question category and metric. The fusion report selects 5,776 questions mapped to the six capabilities below from the five fixed benchmarks. Every question has equal weight; BEAM contributes its question-level rubric mean, not individual rubric scores.

| Capability | What a Correct Answer Requires | Representative Benchmark Tasks |
| :--- | :--- | :--- |
| **Factual Recall** | Accurately recall previously stated explicit facts | LoCoMo single-hop (cat 4); LongMemEval user/assistant facts; BEAM `information_extraction`; MemBench `simple`; HaluMem `Basic Fact Checking` |
| **Multi-Hop Synthesis** | Synthesize and reason over multiple disjoint evidence spans | LoCoMo multi-hop (cat 1); LongMemEval `multi-session`; BEAM `multi_session_reasoning`; MemBench `aggregative`/`comparative`; HaluMem multi-hop |
| **Temporal & Ordering** | Answer using precise dates or relative chronological sequence | LoCoMo temporal (cat 2); LongMemEval `temporal-reasoning`; BEAM `temporal_reasoning` & `event_ordering` |
| **Memory Update** | Answer strictly with the latest valid fact after dynamic updates | State and fact update questions across LongMemEval, BEAM, MemBench, and HaluMem |
| **Refusal & Boundary** | Correctly identify unmentioned topics and politely refuse | LongMemEval `_abs` abstention; BEAM `abstention`; HaluMem `Memory Boundary` |
| **Personalization** | Strictly adhere to previously established user preferences | LongMemEval `single-session-preference`; BEAM `preference_following` |

> **Excluded from 6-Capability Fusion (Preserved in Native Reports)**: LoCoMo category 3 open-domain common-sense questions, BEAM contradiction/instruction/summarization tasks, MemBench `highlevel`/`highlevel_rec`/`noisy`/`post_processing`, and HaluMem `Memory Conflict` / `Generalization & Application`.

Scores and efficiency are reported separately. Undecidable or failed judgments reduce scoring coverage and make a run ineligible for formal fusion. See the [experiment and reporting guide](docs/guide/experiments-and-reporting.md) for details.

## Experiment outputs

Every run isolates outputs inside its own `outputs/<run_id>/` directory. `run` and fresh `ingest` refuse to overwrite a non-empty run directory. Use `query` (after completion) or explicit `ingest --resume` (for incomplete static ingest) to reuse the verified `ingest` directory:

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
| `--server-url` | `-u` | `http://127.0.0.1:8002` | `http://127.0.0.1:8002` | HTTP base URL of the Memory Server under test (`query` / `ingest --resume` warns on `stderr` if changed). |
| `--server-method` | - | `None` (`undeclared` on `run`/`ingest`; inherited on `query`/`ingest --resume`) | String (e.g., `mem0`) | Caller-declared Memory Server name saved in `manifest.json` (formal `aggregate` rejects `undeclared`). |
| `--server-version` | - | `None` (`undeclared` on `run`/`ingest`; inherited on `query`/`ingest --resume`) | String (e.g., `v1.2`) | Caller-declared Memory Server version/config id saved in `manifest.json` (formal `aggregate` rejects `undeclared`). |
| `--max-workers` | `-w` | `1` | Integer (e.g., `4`, `10`) | Concurrent conversation workers; outputs are persisted per conversation and sorted deterministically. |
| `--run-id` | - | Auto-generated unique id | String (e.g., `exp_locomo_01`) | Experiment id under `outputs/{run_id}/`. Occupied directories fail (`query` and `ingest --resume` require existing `--run-id`). |
| `--resume` | - | `False` | Flag (`ingest` only) | Explicitly replay all sessions from start for an incomplete static `ingest` run (rejected on streaming `halumem`). |
| `--timeout-seconds` | - | `1800` | Positive float | HTTP read timeout for `/ingest` and `/retrieve`. |
| `--print-config` | - | `False` | Flag | Print effective API-key-redacted config snapshot as JSON and exit. |
| `--project-root` | - | `.` | Path string | Root directory path of the project. |

### 2. Metrics, Offline Reuse & Aggregate Options

| Option | Scope | Default | Description |
| :--- | :--- | :--- | :--- |
| `--metrics` | `run`, `eval` | Profile `default_metrics` | Comma-separated metrics (`f1`, `exact_match`, `llm_judge`). |
| `--mock-llm` | `run`, `query`, `answer` | `False` | Mock answer model (judge calls still depend on selected metrics) (`is_mock=true`; excluded from formal `aggregate`). |
| `--run-dir` | `answer`, `eval` | **Required** | Target run directory under `outputs/` (or explicit path). |
| `--runs` | `aggregate` | **Required** | Explicit list of run directories to validate and aggregate. |
| `--diagnostic` | `aggregate` | `False` | Allow non-formal diagnostic report (`provisional=true`) for incomplete/mock/smoke/subset runs. |
| `--output` | `aggregate` | `None` | Optional JSON file path to write the fusion report. |
| `-c`, `-q`, `--max-sessions`, `--max-turns` *(debug options)* | `run`, `ingest`, `query` | `None` | Truncate dataset for diagnostic sanity checks (`dataset_was_truncated=true`; rejected by formal `aggregate`). |

## Development and tests

```bash
uv sync --group dev
uv run pytest -q
```

The default test suite uses local HTTP and mock models, with no external model API calls. Full dataset-loading tests require local `data/`. Real memory-system performance and full benchmark scores require separate experiments.

- [Architecture](docs/architecture.md)
- [Technical guide](docs/guide/README.md)
- [Benchmark protocols and known differences](docs/research/benchmark-protocols.md)
- [Testing](docs/testing.md)

## License

See [LICENSE](LICENSE). Upstream benchmark datasets and code remain subject to their respective licenses.
