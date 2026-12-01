# Hotel Booking Analytics & RAG System

[![CI](https://github.com/michalfrackowiak/hotel-rag/actions/workflows/ci.yml/badge.svg)](https://github.com/michalfrackowiak/hotel-rag/actions/workflows/ci.yml)

## Overview

This project is an interactive system that processes hotel booking data, generates dynamic analytics, and supports retrieval-augmented question answering (RAG). The system uses a REST API built with FastAPI, a PostgreSQL database for data storage, and a Streamlit-based frontend for interactive visualization and user interaction.

## Project planning

See the [Product and Engineering Roadmap](ROADMAP.md) for prioritized releases, planned features, extensions, improvements, success metrics, and delivery criteria. All 53 roadmap checklist items are **marked**, and the shipped scaffolding is covered by lint, formatting, type checks and 715 passing tests (5 optional skips) — but **Phase 4 controls are scaffolds/flags-off by owner decision (D1–D8)**: identity, RBAC/tenant enforcement, TLS/secrets, durable jobs, load tests and the 99.9% SLO are deferred, and quality/capacity numbers remain PROPOSED. Production gates are tracked in [DECISIONS.md](DECISIONS.md); all eight owner decisions are recorded (five on 2026-11-26, three on 2026-11-27). A recorded policy decision does not mean the control is implemented — see the implementation prerequisites and negative tests in DECISIONS.md. The architecture records are in [docs/adr](docs/adr/README.md). Verification is clean: `ruff check`, `ruff format --check`, `mypy backend`, 715 passed / 5 optional skips, and a clean `pip-audit` on the full transitive lock. An [opt-in nightly real-Ollama eval gate](.github/workflows/eval-nightly.yml) produces evidence only — all thresholds remain **PROPOSED** (D4), and no quality score has been measured here. [Staged drill scripts](scripts/drills/README.md) have empty evidence directories: no drill has been run or passed.

The consolidated [review and verification summary](docs/REVIEW_SUMMARY.md) records the 40 findings, their resolutions and the independent review outcomes. The review pull request was merged as `1bb5e45`; see the full [findings register and update plan](UPDATE_PLAN.md).

## Features

- **Analytics:** Generate interactive charts for revenue trends, cancellation rates, geographical distribution, booking lead time, ADR distribution, stay duration, and monthly trends.
- **Question Answering:** Utilize a RAG pipeline combining FAISS, LangChain, and the Ollama model to answer natural language questions about hotel bookings.
- **Dynamic Data Updates:** Insert new booking records and automatically update insights using PostgreSQL triggers and notifications.
- **Health Check:** Monitor the health status of core components including the database, vector store, and QA chain.

## Tech Stack

- **FastAPI & Uvicorn:** Fast, asynchronous REST API development.
- **PostgreSQL:** Reliable, scalable relational database with real-time notifications.
- **Pandas, Matplotlib, Seaborn, Plotly:** Data manipulation and interactive visualization.
- **Streamlit:** User-friendly frontend for real-time dashboard display.
- **LangChain with Ollama (phi4:latest):** RAG pipeline for high-quality context-aware question answering.
- **Ollama Embedding Model (nomic-embed-text):** Advanced text encoder for accurate embeddings.
- **FAISS:** Efficient vector search and storage for retrieving insights.

## Architecture Design
![System Architecture Design](images/hotel_booking_architecture.png)

## User guide

![Hotel RAG user workflow](images/user_guide_workflow.svg)

This guide walks through a normal session in the Streamlit frontend at
`http://localhost:8501`. Complete [Installation and Setup](#installation-and-setup) first.
The same actions are available through the [REST API](#api); the frontend simply calls it.

### 1. Prepare your data

1. Start with the bundled dataset: `python -m backend.seed` (with Alembic applied, see
   [Database migrations and seeding](#database-migrations-and-seeding)) loads the default
   `Datasets/hotel_bookings_cleaned.csv`; pass `--csv Datasets/hotel_bookings_sampled_5k.csv`
   for the 5k sample. Or import your own CSV through the import API: `POST /api/v1/imports/preview`
   first, then `POST /api/v1/imports`. The Streamlit **Data** panel does not upload files; it only
   creates development synthetic records.
2. Always preview an import first. The preview reports column mapping, required-column problems
   (`hotel` and `is_canceled` are mandatory), duplicates and row-level errors. Nothing is written
   until you commit. The commit returns an `import_id` you can later roll back.
3. Development-only synthetic record generation is disabled by default (`SYNTHETIC_DATA_ENABLED=false`)
   and is not a production ingestion path.

See [CSV_IMPORT.md](docs/CSV_IMPORT.md) and [DATA_MANAGEMENT.md](docs/DATA_MANAGEMENT.md).

### 2. Set global filters

Open the **Global filters** panel in the sidebar (it is expanded by default). Available filters:

| Filter | Meaning |
|---|---|
| `hotel`, `country`, `market_segment` | Case-sensitive exact matches. |
| `is_canceled` | `1` = cancelled, `0` = completed stays. |
| `arrival_date_year` | Exact arrival year. |
| `month_from` / `month_to` | Inclusive month-of-year range, applied across every year. |
| `arrival_date_from` / `arrival_date_to` | Inclusive chronological date range (handles year boundaries; the day is ignored). |
| `dataset_version` | Pins rows to an imported source version. |

Filters combine with **AND**, and an empty field means "no filter". The active filters are shown
above the dashboard and repeated in each chart caption and answer citation, so you can always tell
what scope produced a number. Do not combine `month_from`/`month_to` with a date range if you want
a single chronological window. Full semantics: [FILTERS.md](docs/FILTERS.md).

### 3. Generate and read the dashboard

Click **Generate Analytics Report** in the sidebar. The dashboard shows a KPI strip (revenue,
ADR, bookings, cancellation rate, lead time, average stay, and RevPAR/occupancy where the data
permits) and seven charts: revenue trend, cancellation rate, top-countries distribution, lead
time, ADR distribution, stay duration and monthly bookings.

For each chart you can:

- switch between `Original`, `Line` and `Bar` (keep `Original` for the ADR box plot — line/bar conversion is not meaningful for it),
- sort by X or Y ascending/descending,
- read the accessible text table beneath the figure (the same values as the graphic),
- download the displayed table as CSV (`⬇️ Download chart data (CSV)`).

Missing data, unreadable figures and long requests have explicit messages rather than blank panels.
See [PRESENTATION.md](docs/PRESENTATION.md) and [USABILITY.md](docs/USABILITY.md).

### 4. Compare periods and segments

Expand **Compare** in the sidebar to compare a filtered slice across periods, years, hotels,
countries or market segments. Absolute and percentage changes use the same metric definitions as
the dashboard, so a comparison never recalculates revenue or cancellation rate differently.
API equivalent: `POST /api/v1/compare`.

### 5. Ask a question

Type into **Ask a question** and press Enter. Example questions:

- "What was the total revenue in February 2015?"
- "How did City Hotel cancellations compare in 2015 and 2016?"
- "Show revenue for GBR bookings."

The question is classified before retrieval: unsupported requests are refused, vague requests ask
for clarification, and only supported questions reach the model. If you omit a `session_id`, the
server creates one and returns it; subsequent questions in that conversation keep bounded history
(default 40 messages, 60-minute inactivity TTL). Use the **Conversations** panel to reuse, rename
or delete a conversation. See [Chat sessions](#chat-sessions) and
[CHAT_MANAGEMENT.md](docs/CHAT_MANAGEMENT.md).

> **Chat requires RAG mode.** The default Compose/API configuration is analytics-only
> (`RAG_ENABLED=false`). To enable chat, start with `docker compose --profile ollama up --build`
> and `RAG_ENABLED=true`; readiness returns `503` in analytics-only mode by design.

### 6. Read citations and inspect the data

Every grounded answer includes citations with the metric, source dataset and version, period,
active filters and supporting values. Use **Inspect rows** beside an answer (`POST /api/v1/chat-sources`)
to see the bounded, filtered rows behind it. If no evidence was retrieved, the answer is a fixed
refusal or clarification — no figure is invented. Quality thresholds are still **PROPOSED** and no
real-model score has been measured in this repository; see
[Retrieval evaluation](#retrieval-evaluation) and [CHAT_SOURCES.md](docs/CHAT_SOURCES.md).

### 7. Save a view and export a report

- **Saved views:** expand the panel, name the current filter/dashboard configuration, then load,
  duplicate, share or delete it. Ownership is checked against the resolved caller; verified
  role enforcement is deferred (D1/D2).
- **Export:** choose CSV or self-contained HTML in the **Export** panel. HTML includes provenance,
  a KPI summary, the filtered row table, metric definitions and optional static chart tables. CSV
  and HTML exports use the approved row-level allowlist: raw `adr` and `revenue` are **not**
  exported as booking columns; KPI aggregates remain available. PDF is not supported — print the
  HTML report to PDF with your browser. See [EXPORT.md](docs/EXPORT.md).

### 8. Give feedback

Use the helpful / not-helpful control after an answer and optionally add a correction comment and
an evaluation-case id. Comments are redacted on write, session ids are salted hashes, and redact
and delete are restricted to the submitting owner key. The privacy-safe review list is readable by
anyone who can reach the API until verified identity lands (D1). See [FEEDBACK.md](docs/FEEDBACK.md).

### 9. Troubleshooting quick reference

| Symptom | What to check |
|---|---|
| `GET /health/ready` returns `503` | Expected in analytics-only mode (`RAG_ENABLED=false`); otherwise the database or vector index is unavailable. `GET /health/live` stays `200`. |
| Charts are empty | Your filters exclude all rows, or analytics were not generated yet. Clear filters and regenerate. |
| Answer is a refusal/clarification | The question was outside the supported analytic scope or too vague; rephrase with a metric and period. |
| HTTP `413` | JSON body exceeded 1 MiB (multipart uploads have their own 5 MiB ceiling). |
| HTTP `429` | Rate limit or model-token quota reached; retry later. |
| Error mentions a `request_id` | Copy it and match `[request_id=...]` in the server logs; responses never expose stack traces or secrets. |

### 10. Keyboard and accessibility

Tab/Shift+Tab move between the chart selector, filters, buttons and chat input; Enter activates
buttons and arrow keys change selections. Status is never colour-only, and every chart has a text
table for screen readers. The bundled UI language is English; an unsupported `UI_LANGUAGE` falls
back to English with a warning. See [USABILITY.md](docs/USABILITY.md).

## Installation and Setup

### Prerequisites

Ensure you have the following installed:

- Python 3.11 (the supported runtime; see `.python-version`)
- pip (Python package manager)
- Ollama software
- PostgreSQL
- Hotel Booking Dataset [ hotel_bookings_sampled_5k.csv ] 

### Step-by-Step Guide

1. **Clone the Repository**

   ```bash 
   git clone https://github.com/michalfrackowiak/hotel-rag.git
   cd hotel-rag
   ```
2. **Create a Virtual Environment** (Recommended)
   
   ```bash 
   python -m venv myenv
   source myenv/bin/activate  # On Windows: myenv\Scripts\activate
   ```
3. **Install Dependencies**
   
```bash
pip install -r requirements.lock.txt
```
   
   Direct dependencies are declared in `requirements.in` and pinned in
   `requirements.txt` and `requirements.lock.txt`. After changing
   `requirements.in`, regenerate the full transitive lock with:

   ```bash
   python -m pip install pip-tools
   pip-compile requirements.in --output-file requirements.lock.txt
   ```

4. **Configure Environment and Set Up ollama and PostgreSQL DB**

   Copy the example environment file and adjust the values for your setup:

   ```bash 
   cp .env.example .env
   ```

   - Ollama pull phi4:latest [ Your Choice ]
   - Ollama pull nomic-embed-text [ Your Choice ] 
   - Create the schema and load data with Alembic and the seed command (see
     [Database migrations and seeding](#database-migrations-and-seeding)); no
     manual SQL is required.
      
5. **Run the application**

- *Start the Backend:*

   ```bash
   cd backend
   uvicorn main:app --reload
   ```

- *Run the Frontend:*

   ```bash
   cd frontend
   streamlit run main.py
   ```

   
6. **Access the Application**
   - Open your browser and go to http://localhost:8501

## Local orchestration with Docker

Compose provides the full local stack: PostgreSQL, the FastAPI backend, and the
Streamlit frontend. Ollama and RAG are optional: choose one of the two modes
below. Run these commands from the repository root with Docker and the Compose
v2 plugin installed.

1. **Configure secrets and mode.** Copy `.env.example` to `.env`, replace the
   example password (`your_database_password`) with a strong, real password
   before deploying, and choose `RAG_ENABLED`:

   ```bash
   cp .env.example .env
   # edit .env:
   #   DATABASE_PASSWORD=<strong database password>
   #   RAG_ENABLED=false   # analytics-only core stack
   #   RAG_ENABLED=true    # chat/RAG with Ollama (mode B below)
   ```

2. **Bootstrap the database** (shared by both modes). The backend reads
   `hotel_bookings` during startup when RAG is enabled, so apply migrations
   before starting the full stack. `Datasets/` is mounted read-only into the
   backend container so the default seed CSV is available without being baked
   into the image:

   ```bash
   docker compose up -d db
   docker compose run --rm backend alembic upgrade head
   docker compose run --rm backend python seed.py --dry-run   # validate only
   docker compose run --rm backend python seed.py --truncate  # optional import
   ```

3. **Mode A — core stack, analytics only (no Ollama).** Keep
   `RAG_ENABLED=false` in `.env` (Compose also defaults to `false` when it is
   unset). Startup skips RAG initialization and the notification listener, so
   the backend runs without Ollama. `POST /api/v1/ask` returns `503`, and
   readiness (`/api/v1/health`) reports RAG as not ready; analytics still work.

   ```bash
   docker compose up --build
   ```

   Frontend: http://localhost:8501 · API docs: http://localhost:8000/docs

4. **Mode B — chat/RAG with Ollama.** Set `RAG_ENABLED=true` in `.env` and
   start with the optional `ollama` profile. Models are not shipped in the
   image; pull them once into the named model volume (later starts reuse them):

   ```bash
   docker compose --profile ollama up --build
   docker compose --profile ollama exec ollama ollama pull phi4:latest
   docker compose --profile ollama exec ollama ollama pull nomic-embed-text:latest
   ```

   With RAG enabled, startup still fails loudly if Ollama or the database is
   unavailable; degraded mode is only used when `RAG_ENABLED=false`.

5. **Run migrations or seed later** inside the already-running backend
   container:

   ```bash
   docker compose exec backend alembic upgrade head
   docker compose exec backend python seed.py --dry-run
   ```

6. **Persistence and cleanup.** PostgreSQL data and Ollama models live in the
   named volumes `postgres_data` and `ollama_data`, so they survive container
   restarts and recreation. Stop and remove containers with:

   ```bash
   docker compose down
   ```

   `docker compose down -v` also deletes both named volumes and therefore all
   database data and pulled models; use it only for a clean slate.

## Database migrations and seeding

Database schema changes are managed exclusively through **Alembic migrations**.
The SQLAlchemy models in `backend/models.py` describe the `hotel_bookings`
table (including NOT NULL columns, CHECK constraints, and indexes), and
`migrations/versions/0001_create_hotel_bookings.py` creates it. Migrations are
the supported schema path: do **not** create or alter tables with manual SQL,
and no manual SQL is required.

The migration connection URL is read from the same environment-based settings
as the application (`DATABASE_*` in `.env`, loaded via `backend/config.py`).
No URL or password is stored in `alembic.ini` or in any migration file. Make
sure `.env` is configured with a real `DATABASE_PASSWORD` before running the
commands below from the repository root.

### Apply and inspect migrations

```bash
alembic upgrade head     # create/update the schema to the latest revision
alembic current          # show the currently applied revision
```

### Roll back a migration

```bash
alembic downgrade -1     # revert the most recent migration
```

The `0001` downgrade drops the indexes and then the `hotel_bookings` table
(together with its CHECK constraints), returning the schema to its
pre-migration state. Roll back deliberately: data inserted after the migration
is removed along with the table. Re-apply with `alembic upgrade head` when
needed.

### Seed / import the dataset

With the schema in place, load `Datasets/hotel_bookings_cleaned.csv`:

```bash
python backend/seed.py                          # append validated rows
python backend/seed.py --csv path/to/file.csv   # import a different CSV
python backend/seed.py --dry-run                # report counts only, no writes
python backend/seed.py --truncate               # delete existing rows, then import
```

- `--dry-run` validates the CSV and logs how many rows would be inserted
  without connecting to or writing to the database.
- Without `--truncate`, rows are appended; duplicate detection is not part of
  this command.
- `--truncate` is opt-in and always logs a warning before deleting all existing
  rows in `hotel_bookings`. The delete and the batched inserts run in a single
  transaction, so a failed import never leaves the table empty or partially
  populated.
- Missing/NaN values are stored as `NULL`; invalid rows (missing `hotel`,
  `is_canceled` outside `0`/`1`, negative `adr` or stays) are skipped and
  counted in the summary. `revenue` is computed as `adr × (week + weekend
  stays)` when it is absent from the CSV.
- The seed command uses the shared engine from `backend/data_gen.py`. Only row
  counts and the CSV file name are logged, never the connection URL or password.

## API

The REST API is versioned and served under the `/api/v1` base path (configurable
with `API_PREFIX`; interactive OpenAPI docs are available at `/docs`).

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/api/v1/ask` | Ask a question with `{"question": "...", "session_id": "..."}`; `session_id` is optional. |
| `POST` | `/api/v1/analytics` | Generate the seven Plotly chart JSON strings plus `kpi_summary`. |
| `POST` | `/api/v1/generate-data` | Insert one generated booking record. |
| `DELETE` | `/api/v1/sessions/{session_id}` | Delete one chat session: `{"deleted": true}`, or `404` if unknown. |
| `POST` | `/api/v1/sessions/cleanup` | Remove all expired sessions: `{"removed": <count>}`. |
| `GET` | `/api/v1/health/live` | Liveness probe: always `200` with `{"status": "ok"}`; does not check dependencies. |
| `GET` | `/api/v1/health` | Readiness probe: `200` when all dependencies are ready, `503` otherwise. |
| `GET` | `/api/v1/health/ready` | Readiness probe, same behavior as `/health`. |
| `GET` | `/metrics`, `/api/v1/metrics` | In-process counters/histograms as Prometheus-style plain text (read-only). |
| `GET` | `/observability/status`, `/api/v1/observability/status` | Enabled signals plus current `request_id` / `trace_id` for correlation. |
| `GET` | `/api/v1/auth/me` | Safe identity context (anonymous while `AUTH_ENABLED=false`). |
| `POST` | `/api/v1/compare` | Compare a filtered slice across periods, hotels, countries or segments using the shared metric definitions. |
| `POST` | `/api/v1/export` | Export a filtered CSV or self-contained HTML KPI report with provenance. Row-level `adr`/`revenue` are **not** exportable under the approved classification policy (D7). |
| `POST` / `GET` | `/api/v1/imports/preview`, `/api/v1/imports`, `/api/v1/imports/{import_id}` | Preview, start and inspect CSV imports; `POST /api/v1/imports/{import_id}/rollback` reverts one import. |
| `GET`, `POST`, `PUT`, `PATCH`, `DELETE` | `/api/v1/views`, `/api/v1/views/{view_id}` | Create/list, read, update and delete saved views; `PATCH /views/{view_id}/share` and `/views/{view_id}/duplicate` are also available. Provisional owner checks exist; verified ownership/RBAC enforcement is deferred (D1/D2). |
| `GET`, `POST`, `PATCH`, `DELETE` | `/api/v1/conversations`, `/api/v1/conversations/{session_id}` | Create/list, read, rename and delete conversations. |
| `GET`, `POST`, `PATCH`, `DELETE` | `/api/v1/feedback`, `/api/v1/feedback/{feedback_id}` | Submit/list feedback, read `/api/v1/feedback/summary`, redact (`PATCH /feedback/{feedback_id}/redact`) and delete. |
| `POST` | `/api/v1/chat-sources` | Bounded row inspection behind a cited answer, using the analytical-column allowlist. |

`/health/live` reports only that the process is running. `/health` and
`/health/ready` probe the database and the RAG state: they return HTTP `200`
with `{"status": "ready", "dependencies": {...}}` only when both are available,
and HTTP `503` with `{"status": "not ready", "dependencies": {...}}` otherwise.
Dependency details are client-safe status strings; failure details are logged
server-side only.

All errors use the same body: `{"detail": "...", "code": "...", "request_id": "..."}`.
`detail` is always a string and `request_id` correlates the response with server logs.
Every response also includes an `X-Request-ID` header carrying that same id, so
errors can be matched to their `[request_id=...]` entries in the server logs (and
successful requests can be correlated the same way).

### Opt-in enforcement middleware

`AUTHORIZATION_ENFORCED` and `TENANT_ISOLATION_ENFORCED` are **opt-in flags that
default to `false`**. The middleware scaffold in `backend/main.py` plus
`backend/route_guards.py` implements the approved role matrix when enabled, but
no route is gated in v1: roles are not verifiable until identity lands (D1),
object ownership is checked unconditionally against the resolved caller (the
verified subject when auth is on), while *permission* enforcement remains opt-in
and off by default (D2); multi-tenancy is out of scope by decision (D3). The `X-User-Role` / `X-User-ID` headers are provisional
development inputs, never an enforcement source once guards are on. See
[docs/AUTHORIZATION.md](docs/AUTHORIZATION.md) and
[docs/TENANT_ISOLATION.md](docs/TENANT_ISOLATION.md) for the intended contracts
and [DECISIONS.md](DECISIONS.md) for the deferrals and negative tests required
before any flip.

## Chat sessions

Chat history is **in-memory and isolated per session**: there is no process-wide
conversation shared between callers. `POST /api/v1/ask` accepts an optional
`session_id` (a trimmed, non-blank string of at most 128 characters). When it is
omitted, the server generates a uuid4 hex id and returns it as `session_id` in
the response; clients should persist that value and send it with every later
question in the same conversation. A session only ever sees its own messages.

- History is bounded by `SESSION_MAX_MESSAGES` (default `40`, range `1`–`1000`).
  When the bound is exceeded, the oldest messages are dropped first, keeping
  whole user/assistant pairs where possible.
- A session expires after `SESSION_TTL_MINUTES` (default `60`, range `1`–`10080`)
  without activity. Asking a question refreshes the timer; an expired id is
  deleted and reused as a fresh, empty session, so old history never returns.
- `DELETE /api/v1/sessions/{session_id}` removes one session immediately
  (`{"deleted": true}`; unknown ids return a unified `404`).
  `POST /api/v1/sessions/cleanup` removes all expired sessions and reports
  `{"removed": <count>}`. Both are optional: expiry also happens lazily when a
  session is accessed.
- The Streamlit frontend creates a session id in `st.session_state`, sends it
  with each question, adopts the id returned by the server, and offers a
  **New chat** button that clears local history and best-effort deletes the old
  server-side session.

By default sessions live only in the backend process and are cleared on restart;
no database is involved. **Optional file persistence** is opt-in via
`CHAT_SESSION_PERSISTENCE_PATH` (unset by default): when it is set, sessions are
written to that path and restored on restart.

## Answer citations

`POST /api/v1/ask` returns a `citations` array alongside `answer` and
`session_id`. Each citation comes only from an insight document retrieved for
that question and records: `metric`, `source`, `dataset_version`, `period`
(`null` when unbounded), active `filters`, `supporting_values` (the underlying
metric rows), `text` (the retrieved insight snippet), and `score` (the retrieval
score when the store provides one). Duplicate documents with the same metric,
period and text are collapsed. When retrieval returns no documents, `citations`
is an empty array. The Streamlit frontend shows them in a compact **Sources**
expander below each assistant answer and ignores the field when talking to an
older backend.

## Safe behavior

`POST /api/v1/ask` includes a `status` alongside `answer`, `session_id` and
`citations`:

- `answered` — the question is a supported analytics request, retrieval found
  sufficient evidence, and the answer was generated from that context.
- `refused` — the question is outside the supported analytics domain, or no
  retrieved document met the evidence threshold. The answer is a fixed,
  non-sensitive refusal, `citations` is empty, and no model is called.
- `clarification` — the question is ambiguous (for example a vague comparison
  or a period without a metric). The answer asks the user to specify the metric
  and/or period; `citations` is empty and no model is called.

The safety gate is deterministic and keyword based; it never generates text or
figures. The prompt additionally instructs the model to answer **only** from
the retrieved context, to never invent or estimate a figure, and to return the
exact refusal string when the context is insufficient. An empty retrieval
result is always insufficient. Score filtering is controlled by
`RAG_RELEVANCE_THRESHOLD` (default `0.0`): a threshold `<= 0` disables score
filtering entirely, so only the no-documents gate applies. When the threshold
is positive, it is a **maximum distance** if `RAG_SCORE_IS_DISTANCE=true`
(the default, matching FAISS `IndexFlatL2`, where lower is better) or a
**minimum similarity** if it is `false` (higher is better). Documents with no
score are accepted either way. Both the question and the safe answer are
recorded in the session history. The frontend shows a subtle status caption for
`refused` and `clarification` and renders `answered` messages normally.

## Provider configuration

Ollama is the only implemented model provider: `LLM_PROVIDER` accepts only
`ollama`, and other values fail fast at startup. Model names, embedding
dimensions, temperature, request timeout, retries, token limits, keep-alive and
retrieval depth (`k`) are set through environment variables in `.env` (see
`.env.example`) and validated by `backend/config.py`. Changing them requires no
code edits — just restart the backend. The timeout is forwarded to both Ollama
clients and retries bound transient generation failures; embedding dimensions
remain traceability metadata because the SDK derives them from the model.
Keep-alive applies to generation only. Non-Ollama providers are not implemented
and are not permitted by owner
decision 2026-11-26 (ADR-0006 is accepted for v1 as local Ollama only).

See [docs/PROVIDERS.md](docs/PROVIDERS.md) for the full setting table with
defaults and ranges, versioned model/index traceability, and the redaction and
evaluation requirements for any future provider.

## Retrieval evaluation

The versioned retrieval evaluation set lives in `evals/v1/eval_set.jsonl` (see
[`evals/VERSION.md`](evals/VERSION.md)). Version 1 holds 110 unique questions
spanning revenue, cancellation, ADR, lead time, stay, geography, monthly trends,
filters, ambiguity and unsupported requests. Each case records its expected
classification (`supported` / `ambiguous` / `unsupported`), metrics, filters,
period, source aggregate or golden-fixture rows, and 1–3 acceptable answers.
All concrete figures are derived from `tests/fixtures/golden_bookings.csv` and
`golden_expected.json`; no values are invented. `review_status: "reviewed"` means
the case passed mechanical checks (stable wording, classification verified with
`backend/safety.py`, golden-fixture-derived answers) — **human sign-off is still
required before using the set as a quality gate**.

Run the deterministic offline harness (standard library + `backend/safety.py`
only; no LLM, network, database, pandas or FAISS):

```bash
python evals/evaluate.py --set evals/v1/eval_set.jsonl --out evals/results/v1_initial.json
```

It writes a JSON report with case totals, classifier-agreement and per-category
counts, a schema check, and a list of mismatches. Pass `--index <manifest.json>`
for an optional, informational check that document metadata contains the
expected metric, filters and period. The report never claims Recall@5,
grounded-answer or refusal/clarification scores: those fields are `null` with an
explicit note because they require a separate reviewed run with a real Ollama
model and a populated index.

An opt-in nightly job ([`eval-nightly.yml`](.github/workflows/eval-nightly.yml)) and
[`evals/run_model_eval.py`](evals/run_model_eval.py) can produce a measured artifact; it never gates
PR CI or overwrites the tracked [`model_eval.template.json`](evals/results/model_eval.template.json),
which stays `not_measured`. All thresholds in that report are **PROPOSED** (D4); no quality score has
been measured here, and independent refusal labels require human review.

`tests/test_eval_set.py` checks the set contract and that the safety gate agrees
with every case. To add a new set, copy `evals/v1/` to `evals/v2/`, keep old
versions unchanged, and document the new version in `evals/VERSION.md`.

### Retrieval experiments

[`docs/RETRIEVAL_EXPERIMENTS.md`](docs/RETRIEVAL_EXPERIMENTS.md) reports an
offline comparison of metadata filtering, lexical/vector-proxy retrieval,
hybrid scoring, reranking and `k` values on the eval set. These are **proxy
measurements, not real-embedding results**; production retrieval is unchanged
until the configuration is confirmed with real Ollama embeddings. Regenerate
the measurements with the standard-library-only harness:

```bash
python evals/retrieval_experiments.py --set evals/v1/eval_set.jsonl --out evals/results/retrieval_comparison.json
```

## Network and request limits

- **CORS:** Cross-origin requests are accepted only from the origins listed in
  `CORS_ORIGINS` (JSON list, e.g. `["http://localhost:8501"]`). The allowed
  methods are `GET`, `POST`, `PUT`, `PATCH` and `DELETE`; the allowed headers are
  `Content-Type`, `Authorization`, `X-User-ID`, `X-User-Role` and `X-Trace-ID`
  (`X-User-Role` is ignored once verified identity is enabled). Credentials are
  not allowed and no wildcard origins, methods or headers are used.
- **Payload limit:** JSON request bodies larger than `MAX_REQUEST_BODY_BYTES`
  (default `1048576` bytes / 1 MiB) are rejected with HTTP `413` and
  `code: "payload_too_large"`. The limit counts actual streamed bytes, so a
  chunked/length-less body cannot bypass it; multipart uploads keep their own
  `MAX_UPLOAD_BYTES` (5 MiB) ceiling. Requests without a body (e.g. `GET`) are
  unaffected.
- **Timeouts:** The frontend uses `(connect, read)` timeouts for every API call,
  configured by `FRONTEND_CONNECT_TIMEOUT_SECONDS` (default `5.0`) and
  `FRONTEND_READ_TIMEOUT_SECONDS` (default `30.0`). Database connection attempts
  use `DATABASE_CONNECT_TIMEOUT_SECONDS` (default `10.0`). All values must be
  positive; invalid frontend timeout values fall back to their defaults.

## Abuse controls

Rate limits (rolling per-minute and per-second windows), the upload ceiling,
estimated daily model-token quotas and structured audit lines are configured
through `RATE_LIMIT_*`, `MAX_UPLOAD_BYTES`, `MODEL_DAILY_TOKEN_QUOTA` and
`AUDIT_LOG_ENABLED` in `.env.example`. Caller identity is still a provisional
`X-User-ID` header when `AUTH_ENABLED=false`, so these controls are **not
authentication** in that mode. With verified auth enabled, rate limits and token
quotas are keyed on the verified subject (rotating `X-User-ID` does not reset a
budget) and a coarse per-IP budget runs before the guards. Audit lines cover
`ask`, `export`, conversation/session mutations and 401/403 denials, carrying
only allowlisted actions, salted caller hashes and validated identifiers. The
ADR-0002 authorization matrix is approved (2026-11-26); enforcement is opt-in
and off by default until verified identity exists (D1). See
[docs/ABUSE_CONTROLS.md](docs/ABUSE_CONTROLS.md) for limits, 429 bodies, the
quota estimation caveat and the audit event schema.

## Authentication

Authentication is an **opt-in scaffold** (`AUTH_ENABLED=false` by default); the
decision to defer real OIDC is recorded as D1 and ADR-0001 remains *proposed*.
`GET /api/v1/auth/me` returns a safe identity context (anonymous while
disabled); no other endpoint is gated, and the existing `X-User-ID` headers
remain provisional and unverified. Token signature verification, MFA and IdP
registration require a JWT library and IdP values plus negative tests before
the flag can be flipped. See [docs/AUTHENTICATION.md](docs/AUTHENTICATION.md)
for configuration and the implementation prerequisites.

## Observability

The backend records **in-process, stdlib-only** signals: HTTP counters and a
request-duration histogram, read-only cache counters, one JSON line per log
record with `request_id` / `trace_id`, and structured slow-request warnings.
No collector, agent, metric store, tracer or dashboard server is installed.

- `OBSERVABILITY_METRICS_ENABLED`, `OBSERVABILITY_LOG_JSON` and
  `OBSERVABILITY_SLOW_REQUEST_MS` (see `.env.example`) control the signals.
- `GET /metrics` (or `GET /api/v1/metrics`) renders the snapshot as
  Prometheus-style plain text; `GET /observability/status` (or its prefixed
  form) reports the enabled flags and the ids for that request.
- Every response carries `X-Request-ID`; it also carries `X-Trace-ID`, an
  independent correlation token accepted from the caller's `X-Trace-ID`
  header when well formed. Both ids appear in JSON log lines and in the status
  response. No trace id is used as a metric label.
- JSON logs carry allowlisted correlation/extra fields plus a sanitized,
  truncated `message`; credential-looking patterns in that message are redacted
  **heuristically**, so callers must still avoid logging payloads or personal
  data. Exception text and tracebacks are never serialized (only
  `exception_type`), and `audit` logger lines contain only their documented
  audit fields.

See [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md) for the full signal
inventory, metric names/labels and log schema,
[docs/alerts.md](docs/alerts.md) for **PROPOSED** alert rules that require human
sign-off, and the static
[dashboard example](docs/observability/dashboard.example.json). These endpoints
are unauthenticated until verified identity exists (D1); keep them behind
the same network boundary as `/docs`.

## Frontend robustness

The Streamlit frontend reads its API configuration from the environment:
`FRONTEND_API_ENDPOINT` (default `http://localhost:8000/api/v1`, must be an
absolute http(s) URL), `FRONTEND_CONNECT_TIMEOUT_SECONDS` (default `5.0`) and
`FRONTEND_READ_TIMEOUT_SECONDS` (default `30.0`). Invalid or non-positive
timeout values fall back to those defaults so the UI still starts. Endpoint
validation, timeout parsing, and consistent extraction of API `detail` /
legacy `error` messages (including `code` and `request_id` when present) live
in the shared, Streamlit-free helper module `frontend/api_client.py`, which
`frontend/main.py` imports.

Run the frontend helper unit tests and UI smoke test with:

```bash
pytest tests/test_frontend_helpers.py tests/test_frontend_ui.py
```

The smoke test uses Streamlit's `AppTest` to render the page without clicking
buttons or making network calls, and skips automatically if Streamlit is not
installed.

## Application lifecycle

The backend initializes the RAG index and the database notification listener on
startup via a FastAPI lifespan. On shutdown, the listener is stopped, its
database connection is closed, the SQLAlchemy engine is disposed, and in-process
RAG state is cleared, so services shut down cleanly.

## Index reliability

The FAISS index location is configurable with `FAISS_INDEX_DIR` (default
`faiss_index`). Insight rebuilds (startup and `LISTEN`/`NOTIFY` updates) are
serialized by a process-wide lock: a rebuild waits at most
`RAG_INDEX_LOCK_TIMEOUT_SECONDS` (default `30.0`, must be positive) and times
out loudly rather than racing. Each rebuild writes to a temporary `.faiss-*`
directory beside the live index and then atomically renames it into place,
keeping the previous index as a backup until the swap succeeds; on failure the
backup is restored, the previous in-memory store and QA chain stay in service,
and the exception propagates. Readiness (`is_ready()`) performs a structural
check only: it is healthy when both globals are set and `index.faiss` /
`index.pkl` are present and non-empty. It does not load or validate index
contents on every health request.

`rag.ensure_index_ready()` validates the index before use. When files are
missing or empty it rebuilds from the booking source in the
default `RAG_INDEX_RECOVERY_MODE=rebuild`; with `RAG_INDEX_RECOVERY_MODE=fail`
it raises a clear error instead of silently reporting an unhealthy service.
See `.env.example` for all index settings.

Notification bursts are debounced: the listener coalesces every `NOTIFY` payload
received within `RAG_REBUILD_DEBOUNCE_SECONDS` (default `2.0`, finite, `0`–`3600`;
`0` updates immediately) and triggers a single insight update after the quiet
period. When `RAG_INCREMENTAL_UPDATES=true` (the default) and a payload carries
recognized keys (`arrival_date_year`, `arrival_date_month`, `hotel`, `country`,
`is_canceled`) **and a full year + month period identity**, only insight
documents affected by those keys are recomputed with the shared metric functions
and merged into the index by identity (metric + period + resolved dimensions),
using the same atomic swap. A partial key (for example only `hotel`, `country`
or a year) cannot identify the period-level revenue, cancellation, lead-time and
monthly aggregates it may change, so it conservatively triggers a full rebuild
instead of a merge. The same full-rebuild fallback applies to unknown or keyless
payloads (for example a bare booking id), a missing index, and
`RAG_INCREMENTAL_UPDATES=false`. Answers, citations, provenance metadata and
sessions are unaffected; a failed update propagates and leaves the previous
index and in-memory state in service.

## Security and secrets

- Do not commit real credentials. Configuration is loaded from environment variables
  (see `.env.example`); copy it to `.env` and fill in your own values. `.env` and
  other secret files are gitignored. At startup, `data_protection.secret_policy()`
  rejects an empty `DATABASE_PASSWORD` or a documented placeholder such as
  `your_database_password`; the error names only the setting, never the value.
  `FEEDBACK_SESSION_SALT` stays optional (an unset salt uses a per-process one).
- **Credential rotation:** Earlier versions of this project committed a hardcoded
  database password (`admin`). Any database or environment that ever used that
  value must be treated as compromised: rotate the PostgreSQL password (and any
  other reused credentials) and update `DATABASE_PASSWORD` in your `.env`
  before running the application. Do not reuse `admin` or other default
  passwords.
- Generated artifacts such as FAISS indexes (`faiss_index/`, `*.faiss`,
  `*.pkl`), caches, logs, and local virtual environments are gitignored; do not
  commit them.

## Development tooling

Development tools are declared in the `dev` optional-dependency group in
`pyproject.toml`. Install them into your virtual environment with:

```bash
pip install -e ".[dev]"
```

API tests use `httpx` via this `dev` extra (Starlette's `TestClient` dependency);
the runtime requirements files are unchanged.

Run the following checks from the repository root after activating the virtual
environment:

| Purpose | Command |
|---|---|
| Install dev tools | `pip install -e ".[dev]"` |
| Lint | `ruff check .` |
| Format check (CI / non-mutating) | `ruff format --check .` |
| Apply formatting | `ruff format .` |
| Type-check backend boundaries | `mypy backend` |
| Run tests | `pytest` |
| Run tests with coverage | `pytest --cov=backend --cov-report=term-missing` |

Configuration lives in `pyproject.toml`:

- **Ruff** enforces a 100-character line length and the `E`, `F`, `I`, `UP`, and
  `B` rule sets across the repository. Generated data, notebooks, `__pycache__`,
  and the FAISS index are excluded; `E501` is ignored because line length is
  handled by the formatter. The backend's flat imports (for example
  `from analytics import router`) are registered as first-party for isort.
- **mypy** checks only the `backend/` boundaries, with missing third-party stubs
  ignored and untyped function bodies checked; strict mode is not enabled yet.
- **pytest** adds both the repository root and `backend/` to the import path so
  the backend's flat imports resolve in tests, and uses strict marker handling.
- **Coverage** is measured over `backend/` with branch coverage. The current
  suite reports about **89%**, above the roadmap's 80% target; enforcement is
  intentionally left off pending owner sign-off of the target as an approved gate.

**Verification status:** these checks pass on the current tree —
`ruff check .`, `ruff format --check .`, `mypy backend` (31 source files) and
`pytest tests -q` with 715 passed and 5 optional skips (PostgreSQL integration
tests and the Alembic drill when `TEST_DATABASE_URL` is unset, and real-model
Ollama smoke tests without `OLLAMA_SMOKE=1`). On a new
machine, install the `dev` extra before running them.

## Continuous integration

`.github/workflows/ci.yml` runs on every pull request and on pushes to `main`.
Jobs that install Python packages use the pinned runtime dependencies from
`requirements.lock.txt` plus the `dev` extra, matching local development.

| CI job | What it runs on each PR | Local equivalent |
|---|---|---|
| `lint-and-types` | `ruff check .`, `ruff format --check .`, `mypy backend` | `ruff check .`, `ruff format --check .`, `mypy backend` |
| `unit-tests` | `pytest -m "not ollama_smoke" --cov=backend --cov-report=term-missing --cov-report=xml:coverage.xml -ra` (analytics, API, frontend helper and UI smoke tests; DB-backed tests auto-skip without `TEST_DATABASE_URL`) | `pytest -m "not ollama_smoke"` |
| `integration-tests` | `pytest -m integration -ra` against a disposable `postgres:16` service | `pytest -m integration` |
| `dependency-scan` | `pip-audit -r requirements.lock.txt` for known vulnerabilities in pinned dependencies | `pip-audit -r requirements.lock.txt` |
| `secret-scan` | Gitleaks scan of the repository history for committed secrets | `gitleaks detect --source .` (requires a local Gitleaks install) |

The current full transitive lock passes the dependency audit with no known vulnerabilities; this is
a verification result, not a quality gate or an approval of any PROPOSED number.

The unit-test job publishes `term-missing` and XML coverage reports but does
**not** pass `--cov-fail-under`: the roadmap's 80% target is measured (about
89% today), yet approving it as a blocking CI gate needs owner sign-off.
Coverage reporting remains available locally with
`pytest --cov=backend --cov-report=term-missing`.

The integration job uses the test-only `postgres` credentials and a dedicated
`hotel_test` database in a service container; it never connects to a production
database.

## Analytics golden tests

The analytics regression suite uses tiny, hand-checked fixtures in
`tests/fixtures/`:

- `golden_bookings.csv` — 12 rows covering two hotels, four countries and five
  month/year periods in deliberately shuffled order, with cancelled and
  non-cancelled bookings, a zero-stay booking, and blank `country` / `adr`
  values.
- `golden_expected.json` — expected period revenue, cancellation counts/rates,
  lead times, country counts, hotel ADR and stay values, zero-filled monthly
  counts and the empty-data error body, all computed by hand from that CSV.
- `empty_bookings.csv` — header only, for the empty-dataset path.

Run just these tests with:

```bash
pytest tests/test_analytics.py
```

`tests/conftest.py` sets safe test environment values (`DATABASE_PASSWORD` and
`RAG_ENABLED=false`) before importing the backend and patches
`analytics.pd.read_sql`, so no PostgreSQL or Ollama service is needed.
Documented semantics: blank countries are excluded from the country chart
(`value_counts` drops NaN), blank ADR values are excluded from ADR box points,
zero-stay rows are kept in hotel stay averages, and months with no bookings are
zero-filled in calendar order.

## Shared metric layer

`backend/metrics.py` is the single source of truth for analytical calculations.
It is a pure, DataFrame-in/DataFrame-out module (no database, network or
FastAPI dependencies) used by both the dashboard charts in `backend/analytics.py`
and RAG document generation in `backend/rag.py`. Revenue, cancellation rate,
ADR, stay length, lead time, country counts and monthly bookings therefore use
identical definitions, calendar-month ordering and missing-value handling in
both places; `tests/test_metrics.py` checks that agreement against the same
golden fixtures.

The documented semantics for revenue, cancellation rate, ADR, stay length,
dates, currency, timezone and cancelled bookings are in
[docs/METRICS.md](docs/METRICS.md); the machine-readable source of truth is
`backend/metric_definitions.py` (`METRIC_DEFINITIONS`), checked against the
golden fixture by `tests/test_metric_dictionary.py`.

## Query correctness

The dashboard and the RAG insight rebuild share one filter contract
(`AnalyticsFilters` in `backend/schemas.py`), one in-memory filter helper
(`backend/filters.py`) and one read layer (`backend/repository.py`). Hotel and
country are case-sensitive exact matches, arrival year and `is_canceled` (0/1)
use equality, and `month_from` / `month_to` form an inclusive 1–12 range resolved
through `metrics.month_number`. Rows with null or blank values in a filtered
column are excluded. Month ordering, the January fallback for unknown months and
every downstream null rule come from `backend/metrics.py`; the repository's SQL
`ORDER BY` / month CASE mirrors that contract, so both paths return the same
numbers.

`POST /api/v1/analytics` accepts an optional body such as
`{"filters": {"hotel": "City Hotel", "month_from": 3, "month_to": 4}}`; a
body-less POST still works and applies no filters. Analytical queries select
only the columns the metrics need (never `SELECT *`), bind every filter value as
a SQL parameter, and order deterministically by year and month. Row-level
inspection is bounded by `fetch_sample_rows()` with an explicit `LIMIT`, and
`bookings_by_country_sql()` can push aggregation into PostgreSQL with the same
`country` / `bookings` columns as `metrics.bookings_by_country`. No credentials
are logged. `tests/test_query_correctness.py` checks filter, null and sort
behavior plus compiled SQL shape without a live database.

## Analytics caching

`POST /api/v1/analytics` can cache its final response in a bounded, thread-safe
in-process cache. Keys include the API prefix, dataset version, every filter
field and the provisional `X-User-ID` scope, so different filters or callers
never share an entry. The cache is configured with `ANALYTICS_CACHE_ENABLED`,
`ANALYTICS_CACHE_TTL_SECONDS` and `ANALYTICS_CACHE_MAX_ENTRIES` (see
`.env.example`); set the first to `false` to bypass it entirely. Authorization
decisions, feedback, chat sessions and `/ask` answers are never cached. See
[docs/CACHING.md](docs/CACHING.md) for key composition, invalidation hooks,
observability counters and the ADR-0003 tenant-isolation caveat.

## Provenance

Every analytical artifact carries a reproducibility record: dataset version
(`DATASET_VERSION`, default `dev`), source (`DATASET_SOURCE`, default
`hotel_bookings`), active filters, metric name(s), dimensions, period, a
timezone-aware UTC generation timestamp and the application version.

- **Charts:** stored in each Plotly figure's `layout.meta` inside the seven JSON
  strings returned by `POST /api/v1/analytics`. Chart `data` traces and response
  keys are unchanged.
- **RAG documents:** stored in the metadata of every FAISS document built by
  `update_insights()` with `type`, `metric`, `source`, `dataset_version`,
  `filters`, `period`, `generated_at`, `dimensions` and `supporting_values` (the
  metric row behind the insight).

Both environment variables are optional: the defaults above are used when they
are not set. See `.env.example`.

## API tests

The API suite drives the FastAPI app in-process with
`fastapi.testclient.TestClient` (which uses `httpx`, installed by the `dev`
extra) and needs no PostgreSQL or Ollama service. Run just these tests with:

```bash
pytest tests/test_api.py
```

It covers request validation and safe `422` errors, chat initialization failures
(`503`), analytics success/empty/failure responses (`200`/`404`/`500`), liveness
and readiness under simulated database and RAG outages, and error-handling
guarantees (`X-Request-ID` correlation, generic `500` bodies, and unified `413`
payload-limit errors).

## Integration and smoke tests

Normal CI runs everything except the optional real-model Ollama smoke tests:

```bash
pytest -m "not ollama_smoke"
```

The PostgreSQL-backed tests (`tests/integration/`, marker `integration`) use a
**dedicated test database** and skip only when `TEST_DATABASE_URL` is unset, so a clean checkout
without PostgreSQL still passes. When the variable is set but the database is unreachable, the run
**fails** rather than silently skipping with zero assertions. The fixture creates the tables from
`backend/models.py` before each test and drops them afterwards, and a separate integration test runs
`alembic upgrade head` / `downgrade base` against a temporary schema. Never point
`TEST_DATABASE_URL` at a production database.

Set the variable to a disposable local database; for example (placeholder
credentials only — use your own local test database, not real secrets):

```bash
createdb hotel_test_db
export TEST_DATABASE_URL="postgresql://postgres:test-only-password@localhost:5432/hotel_test_db"
pytest -m "not ollama_smoke"
```

On Windows PowerShell, the equivalent is:

```powershell
$env:TEST_DATABASE_URL = "postgresql://postgres:test-only-password@localhost:5432/hotel_test_db"
pytest -m "not ollama_smoke"
```

The database integration tests cover the real constraints and indexes on
`hotel_bookings` plus the seed CSV validation helper (revenue derivation and
invalid-row skipping). The RAG integration test uses deterministic in-process
fakes for Ollama embeddings and generation, so it builds and writes a real
FAISS index into a temporary directory and exercises `/api/v1/ask` without any
network or model calls.

Real-model checks live separately in `tests/smoke/` under the `ollama_smoke`
marker. They are manual/optional, excluded from the CI command above, and
skipped unless `OLLAMA_SMOKE=1` is set. They require a running Ollama server
with the configured models pulled (`nomic-embed-text:latest` for embeddings and
`phi4:latest` for generation by default):

```bash
OLLAMA_SMOKE=1 pytest -m ollama_smoke
```

Operational drills are staged separately: [`scripts/drills/README.md`](scripts/drills/README.md)
and the manual [`drills.yml`](.github/workflows/drills.yml) workflow capture YAML records into
`docs/resilience/evidence/` and `docs/capacity/evidence/`. Both directories contain only a README
and `.gitkeep`: no drill has been run, passed or approved, and SLO numbers remain PROPOSED (D4).



