# Hotel RAG Product and Engineering Roadmap

> **Status:** Proposed — phases 0–3 shipped and the U0–U2 tranche complete; Phase 4 controls are scaffolds/flags-off by decision
>
> **Planning horizon:** 12 months
>
> **Last updated:** 2026-11-28
>
> **Current stage:** Phases 0–3 delivered; U0–U2 complete (715 passed / 5 optional skips, clean lint/type/audit); Phase 4 enforcement still deferred (D1–D8, [DECISIONS.md](DECISIONS.md))

This roadmap turns the existing hotel booking analytics and question-answering prototype into a secure, reliable, evidence-grounded product. It prioritizes correctness and reproducibility before advanced AI features.

## 1. Product vision

Enable hotel teams to explore booking performance, ask natural-language questions, receive verifiable answers, and share actionable reports without needing to write SQL or manage analytics infrastructure.

### Target users

- **Revenue managers:** ADR, revenue, lead-time, seasonality, and cancellation analysis.
- **Hotel operations teams:** stay patterns, demand changes, and operational reporting.
- **Analysts:** validated datasets, reproducible metrics, exports, and deeper comparisons.
- **Administrators:** secure access, data-source management, auditing, and system monitoring.

### Product principles

1. **Trust before novelty:** dashboard values and chat answers must use the same metric definitions.
2. **Evidence by default:** analytical answers should cite the data, period, filters, and calculation used.
3. **Privacy and least privilege:** secrets, personal data, and tenant data must be protected from the start.
4. **Local-first, provider-flexible:** Ollama remains a local option; other providers are optional and configurable.
5. **Measure AI quality:** retrieval and answer quality require repeatable evaluation, not only manual inspection.
6. **Incremental delivery:** every release should leave the application runnable and tested.

## 2. Current baseline

> This section records the **pre-roadmap prototype** that phases 0–3 set out to
> replace; it is the historical starting point, not a description of the tree
> today. Checkbox status below and the deferrals in
> [DECISIONS.md](DECISIONS.md) are authoritative.

The prototype provided:

- FastAPI endpoints for analytics, generated booking records, health checks, and question answering.
- Seven Plotly analytics views presented through Streamlit.
- PostgreSQL storage and a `LISTEN`/`NOTIFY` listener that triggers insight rebuilds.
- FAISS retrieval over generated analytical summaries.
- Local Ollama generation with `phi4` and embeddings with `nomic-embed-text`.
- A single chat interface and a development-oriented random booking generator.

The constraints that shaped those priorities were:

- Manual setup, unpinned dependencies, and no automated test or CI setup.
- Hardcoded database configuration and permissive development CORS settings.
- A process-global conversation history and in-process mutable AI state.
- Full database reads and full index rebuilds for analytics and data updates.
- Duplicated analytics logic between dashboard and RAG code.
- Prototype health reporting, exception handling, listener lifecycle, and frontend request handling.
- No golden analytics fixtures or RAG evaluation set.

Since that baseline, phases 0–3 have shipped validated configuration, Alembic
migrations and Compose profiles, CI, a shared metric layer with golden fixtures,
bounded session history, citations and a deterministic refusal gate, a 110-case
evaluation set, filter/compare/import/view/export/feedback/chat-sources
endpoints, and in-process observability. Phase 4 items are scaffolds or approved
policy with enforcement deferred by D1–D8; see §5 Phase 4.

## 3. Priorities and release sequence

| Priority | Meaning |
|---|---|
| **P0** | Required for a safe, correct, runnable baseline; do before expanding features. |
| **P1** | High user or engineering value; required for team or production use. |
| **P2** | Differentiating extension; schedule after its dependencies and user demand are validated. |

**Sequence:** `v0.1 Secure baseline` → `v0.2 Reproducible and tested` → `v0.3 Trustworthy analytics and RAG` → `v0.4 Team workflows` → `v1.0 Production ready` → `v1.1+ Ecosystem and intelligence`

Dates are planning ranges, not commitments. A phase exits only when its acceptance criteria are met.

## 4. Roadmap at a glance

| Phase | Target release | Indicative timing | Primary focus | Outcome |
|---|---|---:|---|---|
| **0. Stabilize and secure** | v0.1 | Weeks 1–2 | Configuration, API contracts, lifecycle, security basics | Safe local development baseline |
| **1. Make it reproducible** | v0.2 | Weeks 3–6 | Dependencies, migrations, Docker, tests, CI | One-command setup with repeatable validation |
| **2. Establish trust** | v0.3 | Weeks 7–12 | Shared metrics, grounded RAG, sessions, evaluations | Verifiable analytics and measurable answer quality |
| **3. Add team workflows** | v0.4 | Months 4–6 | Filtering, imports, saved views, exports, feedback | Useful multi-user analytical workflows |
| **4. Production hardening** | v1.0 | Months 7–9 | Auth, isolation, observability, scalability, recovery | Operable and supportable production service |
| **5. Extend the platform** | v1.1+ | Months 10–12+ | Integrations, forecasting, alerts, advanced analysis | Connected hotel intelligence platform |

## 5. Detailed delivery plan

### Phase 0 — Stabilize and secure the prototype

**Objective:** Remove unsafe development assumptions and make failures explicit before building on the current architecture.

#### Updates and improvements

- [x] **P0 — Configuration:** Move database, API, model, CORS, storage, and frontend endpoint settings to validated environment-based configuration; add `.env.example` without real secrets.
- [x] **P0 — Secrets:** Remove hardcoded credentials, rotate any reused credentials, and expand `.gitignore` for local environments, secrets, caches, logs, and generated FAISS indexes.
- [x] **P0 — Dependencies:** Add currently undeclared runtime dependencies, including Plotly and the selected PostgreSQL driver; declare a supported Python version.
- [x] **P0 — API contracts:** Add Pydantic request/response models, input limits, consistent error schemas, correct HTTP status codes, and API versioning.
- [x] **P0 — Network security:** Restrict CORS to configured origins and add request timeouts and payload-size limits.
- [x] **P0 — Application lifecycle:** Replace deprecated startup handling with FastAPI lifespan management; close listeners and database resources cleanly.
- [x] **P0 — Failure behavior:** Do not swallow index-initialization failures or return a healthy response when dependencies are unavailable; separate liveness from readiness.
- [x] **P0 — Error handling:** Log internal exception details with request IDs while returning safe, non-sensitive messages to clients.

**Exit criteria**

- The application starts from documented environment variables with no credentials in source.
- Invalid configuration and unavailable required dependencies fail readiness predictably.
- `/api` schemas are documented in OpenAPI, and malformed requests receive consistent `4xx` responses.
- CORS and client-facing errors expose no secrets, stack traces, or internal connection details.

### Phase 1 — Reproducible setup, tests, and CI

**Objective:** Make development and validation repeatable across machines.

#### Updates and improvements

- [x] **P0 — Dependency management:** Pin compatible direct dependencies, generate a lock file, and standardize on a supported Python runtime.
- [x] **P0 — Project tooling:** Add Ruff formatting/linting, type checking for backend boundaries, pytest, and coverage reporting.
- [x] **P0 — Database lifecycle:** Add Alembic migrations, seed/import commands, indexes, constraints, and a documented rollback approach.
- [x] **P1 — Local orchestration:** Add Dockerfiles and Compose profiles for PostgreSQL, backend, frontend, and optional Ollama; persist database and model data in named volumes.
- [x] **P0 — Analytics tests:** Add golden datasets covering revenue, cancellations, date ordering, missing values, empty data, zero stays, and hotel/country grouping.
- [x] **P0 — API tests:** Test validation, health/readiness, analytics, chat initialization, error handling, and database unavailability.
- [x] **P1 — Integration tests:** Run PostgreSQL-backed tests and mock Ollama in normal CI; keep optional real-model smoke tests separate.
- [x] **P1 — Frontend robustness:** Add configurable API URLs, connection/read timeouts, consistent error extraction, and basic UI smoke tests.
- [x] **P0 — CI:** Run linting, type checks, unit tests, integration tests, dependency scanning, and secret scanning on every pull request.

**Exit criteria**

- A new developer can reach a seeded, working application using one documented bootstrap command.
- Database schema creation no longer depends on manual SQL instructions.
- CI passes on a clean checkout; critical analytics and API paths have regression tests.
- Backend business-logic coverage reaches at least **80%**, with any exceptions documented.

### Phase 2 — Trustworthy analytics and grounded RAG

**Objective:** Ensure charts and natural-language answers are numerically consistent, isolated per user, and evaluated against known expectations.

#### Analytics correctness

- [x] **P0 — Shared metric layer:** Extract validated analytics functions used by both the dashboard and RAG document generation.
- [x] **P0 — Metric dictionary:** Define revenue, cancellation-rate, ADR, stay-length, date, currency, timezone, and canceled-booking semantics.
- [x] **P0 — Query correctness:** Use consistent year/month sorting, null handling, and filter behavior; avoid loading complete datasets for every request.
- [x] **P1 — Provenance:** Attach dataset version, source, filters, metric name, dimensions, period, and generation timestamp to every analytical artifact.

#### RAG quality and chat reliability

- [x] **P0 — Session isolation:** Replace global conversation state with bounded, per-session history and explicit expiration/deletion behavior.
- [x] **P0 — Grounded responses:** Return answer citations containing metric, source dataset/version, time period, filters, and supporting values.
- [x] **P0 — Safe behavior:** Reject ambiguous or unsupported questions, request clarification when needed, and never invent unavailable figures.
- [x] **P1 — Retrieval evaluation:** Create a versioned evaluation set of representative questions, expected metrics, filters, source rows/aggregates, and acceptable answers.
- [x] **P1 — Retrieval improvements:** Compare metadata filtering, hybrid lexical/vector retrieval, reranking, and different `k` values using **offline proxy** results (scaffold/experiment only, not real-embedding measurements — D5/D6).
- [x] **P1 — Index reliability:** Make index location configurable, use atomic index replacement and concurrency protection, and test recovery from corrupted or stale indexes.
- [x] **P1 — Incremental updates:** Recompute only affected aggregates where practical; debounce bursts of database notifications.
- [x] **P1 — Provider abstraction:** Configure model names, embedding dimensions, temperature, timeouts, retries, and token limits without code changes.

**Exit criteria**

- Equivalent dashboard and chat calculations agree on **100% of golden analytics cases** — **PROPOSED target**; golden-fixture tests exist, but no release gate publishes a measured agreement figure.
- Analytical answers include verifiable provenance/citations for **100% of evaluation cases that contain numeric claims** — **PROPOSED target**, not measured; no real-model evaluation runs in CI.
- Establish at least **100 reviewed evaluation questions** spanning metrics, periods, filters, ambiguity, and unsupported requests — the versioned set exists (110 cases), but `review_status: "reviewed"` is a **mechanical check**, not human sign-off.
- Initial quality targets on the evaluation set: **≥85% retrieval Recall@5**, **≥90% grounded-answer score**, and **≥95% correct refusal/clarification behavior** — all **PROPOSED and unmeasured**; the offline report fields are `null`/`not_measured` and require owner approval (D4/D5) before any gate.
- Separate chat sessions cannot read or influence one another in automated tests — covered for the in-memory store and for owner-scoped `/ask` and session access; enforcement flags remain off under D1/D2.

### Phase 3 — User features and team workflows

**Objective:** Move from a demo interface to repeatable workflows for analysts and hotel teams.

#### Dashboard features

- [x] **P1 — Global filters:** Add arrival-date, hotel, country, market-segment, cancellation, and dataset-version filters; show active filters in every view and answer.
- [x] **P1 — KPI summary:** Add revenue, ADR, RevPAR where valid, occupancy where data permits, bookings, cancellation rate, lead time, and average stay.
- [x] **P1 — Comparisons:** Support period-over-period, year-over-year, hotel, country, and segment comparisons with absolute and percentage changes.
- [x] **P1 — Saved views:** Save, name, share, duplicate, and delete filter/dashboard configurations with ownership controls.
- [x] **P1 — Export:** Export filtered tables as CSV and reports as PDF/HTML; include metric definitions, filters, source version, and generation time.
- [x] **P2 — Presentation controls:** Add chart-type selection, sorting, downloadable chart data, and accessible summary tables.

#### Data and chat features

- [x] **P1 — CSV import:** Add schema mapping, validation, duplicate detection, row-level error reports, dry runs, rollback, and import history.
- [x] **P1 — Data management:** Separate development-only synthetic data generation from production booking ingestion and protect mutation endpoints with authorization.
- [x] **P1 — Chat sources:** Display citations and supporting metrics beside each answer; allow users to inspect the underlying filtered table.
- [x] **P1 — Chat management:** Add new/rename/delete conversation actions, bounded history, and optional persistence.
- [x] **P1 — Feedback:** Capture helpful/not-helpful ratings, correction comments, evaluation-set linkage, and privacy-aware feedback review.
- [x] **P2 — Usability:** Improve responsive layout, keyboard navigation, accessibility, empty/loading states, and optional localization.

**Exit criteria**

- A user can import a validated dataset, filter it, ask a cited question, and export the same analytical view.
- Dashboard exports and chat answers preserve identical filters and metric definitions.
- User feedback can be traced to an application version, evaluation case, model configuration, and source version without storing unnecessary sensitive content.
- Accessibility checks cover core dashboard and chat workflows.

### Phase 4 — Production readiness and scale

**Objective:** Operate the application securely and predictably for real teams.

> Phase 4 boxes record **scaffolding and approved policy**, not production
> enforcement. `[x]` means the seam/policy exists; `[ ]` means the capability
> was never implemented. Every deferral is governed by D1–D8 in
> [DECISIONS.md](DECISIONS.md), and no flag has been flipped.

#### Security and administration

- [ ] **P0 — Identity:** Integrate OIDC/OAuth2 or a managed identity provider; support MFA through the identity provider. Scaffold only (`AUTH_ENABLED=false`, `JWKSVerifier` rejects every token) — deferred (D1).
- [x] **P0 — Authorization:** Approved viewer/analyst/administrator matrix and opt-in middleware scaffold; **not enforced** (`AUTHORIZATION_ENFORCED=false`; object ownership is checked against the resolved caller but stays opt-in — D1/D2).
- [ ] **P0 — Tenant isolation:** Enforce organization/property scoping in queries, caches, indexes, conversations and exports. Single-tenant for v1; migration `0004` and `tenancy.py` are inert seams (`TENANT_ISOLATION_ENFORCED=false` — D3).
- [x] **P0 — Data protection:** Field classification, minimization and retention policy are approved; **implementation pending** — no managed secrets, TLS, encrypted backups, deletion job or legal hold (D7).
- [x] **P1 — Abuse controls:** Rate-limit/upload/token-quota/audit scaffolding shipped; keys on the verified subject when auth is on and the provisional `X-User-ID` otherwise, token quota is estimate-only and disabled by default, not authentication (D1).

#### Reliability and performance

- [ ] **P1 — Background work:** Move imports, notifications, indexing, and report generation to durable jobs with retries, backoff, idempotency, and dead-letter handling. In-process queue only; persistence off, no broker or worker (D8).
- [x] **P1 — Data performance:** Indexes and SQL aggregation helpers shipped; full pagination/profiling and capacity targets are unmeasured (D4).
- [x] **P1 — Caching:** Filter/scope-aware in-process cache with invalidation hooks in `data_gen.py`/`imports.py`; tenant isolation is inert and no authorization decision is cached (D3).
- [x] **P1 — Observability:** In-process logs, counters and histogram only; no collector, dashboards or monitored alerts — thresholds PROPOSED (D4).
- [x] **P1 — Resilience:** Health probes, graceful shutdown, backup/restore and rollback **procedures** documented; no drill has been executed or evidenced (D4).
- [ ] **P1 — Capacity validation:** Load-test agreed dataset sizes and concurrent-user targets; test database, model, and worker failures. No load test run; all capacity numbers PROPOSED (D4).
- [ ] **P2 — Scale-out options:** No scale-out for v1 (local FAISS, single Postgres, named volumes, Ollama — D6); dedicated vector search, replicas, object storage and remote providers require a superseding decision.

**v1.0 exit criteria**

- Threat modeling and authorization tests cover cross-user and cross-tenant access attempts — **not met**: enforcement gated on D1–D3.
- Backup restoration and rollback procedures pass a staged disaster-recovery exercise — **not met**: procedures documented, no recorded drill (D4).
- SLOs are documented: **99.9% monthly API availability** is a **PROPOSED, unmonitored target** with no measured baseline, agreed hardware snapshot or named owner (D4); latency budgets are likewise PROPOSED.
- No open critical/high security findings; operational runbooks cover deployment, rollback, indexing, model outage, and data restoration — **partially met**: U0–U1 resolved the critical/high findings in [UPDATE_PLAN.md](UPDATE_PLAN.md), but Phase 4 enforcement stays deferred by D1–D8 and runbooks remain partial.

### Phase 5 — Extensions and advanced intelligence

These items are candidates, not automatic commitments. Prioritize them using user demand, data readiness, measurable value, and operational cost.

| Extension | User value | Required foundation | Priority |
|---|---|---|---|
| **PMS and channel-manager connectors** | Automated, current booking data | Durable jobs, source mappings, secrets, audit logs | P2 |
| **Webhooks and scheduled synchronization** | Near-real-time updates without manual imports | Idempotency, retries, source versioning | P2 |
| **Forecasting** | Demand, ADR, revenue, occupancy, and cancellation forecasts | Sufficient history, backtesting, uncertainty intervals | P2 |
| **Anomaly detection and alerts** | Notify users about unusual cancellations, demand, or ADR | Stable metrics, baselines, alert policies | P2 |
| **What-if scenarios** | Compare price, cancellation, or demand assumptions | Versioned scenarios and transparent assumptions | P2 |
| **Multi-property benchmarking** | Compare properties and portfolios | Tenant-aware authorization and normalized metrics | P2 |
| **Natural-language dashboard builder** | Create charts from approved analytical intents | Shared semantic layer and query validation | P2 |
| **Safe analytical query tool** | Answer questions beyond prebuilt aggregates | Read-only SQL, allowlisted schemas, row/column limits, timeout, tests | P2 |
| **Scheduled reports and subscriptions** | Automated daily/weekly briefings | Background jobs, exports, delivery preferences | P2 |
| **Public API and integration SDK** | Embed trusted metrics in other tools | Stable API contracts, scoped tokens, quotas | P2 |
| **Optional managed AI providers** | Alternative quality/latency/cost profiles | Provider abstraction, governance, redaction, evaluation | P2 |
| **Multilingual analytical Q&A** | Broader team accessibility | Multilingual evaluation and consistent metric citations | P2 |

## 6. Cross-cutting improvement backlog

| Area | Improvement | Priority | Target phase |
|---|---|---:|---:|
| Architecture | Separate API, analytics, persistence, indexing, model provider, and frontend concerns | P0 | 0–2 |
| Data | Use explicit schemas, constraints, migrations, data dictionary, and source versioning | P0 | 1–2 |
| API | Version endpoints, validate inputs, standardize errors, and avoid leaking internal exceptions | P0 | 0 |
| Chat | Per-session bounded history, citations, feedback, and safe refusal behavior | P0 | 2–3 |
| AI operations | Version prompts, embeddings, models, indexes, and evaluation results together | P1 | 2 |
| Performance | Aggregate in SQL, paginate rows, cache safely, and index incrementally | P1 | 2–4 |
| Frontend | Configurable endpoints, timeouts, accessible states, exports, and saved views | P1 | 1–3 |
| Security | Environment secrets, least privilege, RBAC, tenant isolation, auditing, and retention | P0 | 0–4 |
| Reliability | Durable jobs, reconnect/backoff, readiness, observability, backups, and rollback | P1 | 1–4 |
| Documentation | Setup, configuration, architecture, metrics, API, evaluation, operations, and ADRs | P1 | Continuous |

## 7. Success metrics

Baselines must be captured in Phase 1. Targets apply to the agreed reference dataset, hardware, and production workload.

> **Status:** every target below is **PROPOSED and unmeasured** unless a
> recorded owner decision says otherwise (D4). These are design targets, not
> achieved results: no quality gate, SLO monitor, drill or usability study has
> produced these numbers. The evaluation set passes mechanical checks only,
> not human sign-off. The opt-in nightly real-Ollama eval gate is staged but no result has been
> measured; staged drill evidence directories are empty (no drill has passed). All thresholds stay
> PROPOSED (D4).

| Category | Metric | Target (status) |
|---|---|---|
| Correctness | Golden analytics agreement across dashboard, exports, and RAG | **100%** — PROPOSED; golden-fixture tests exist, no measured gate |
| Retrieval | Recall@5 on the evaluation set | **≥85%** — PROPOSED; `null`/not_measured |
| Grounding | Answers supported by cited analytical evidence | **≥90%** — PROPOSED; not measured |
| Transparency | Numeric analytical claims with usable provenance | **100%** — PROPOSED; not measured |
| Safe behavior | Correct refusal or clarification for unsupported/ambiguous questions | **≥95%** — PROPOSED; not measured |
| Isolation | Cross-session and cross-tenant data exposure incidents | **0** — PROPOSED; enforcement deferred (D1–D3) |
| Quality | Backend business-logic test coverage | **≥80%** — configured but not enforced in CI, not met |
| Reliability | Production monthly API availability | **≥99.9%** — PROPOSED, **not monitored**, no baseline (D4) |
| Recovery | Backup restoration and rollback exercises | **Passed before v1.0** — not evidenced; no drill recorded (D4) |
| User value | Users completing the import → analyze → ask → export workflow | **≥90% in usability testing** — PROPOSED; no study |
| Feedback | Helpful-answer rating after citation and filtering features | **≥4/5** — PROPOSED; not measured |

Quality targets should be evaluated by data slice, not only as global averages. A release that improves average quality while regressing a critical hotel, period, language, or question category requires an explicit review.

## 8. Key risks and mitigations

| Risk | Mitigation |
|---|---|
| Hallucinated or inconsistent metrics | Shared metric layer, citations, golden analytics tests, refusal behavior, and evaluation gates |
| Leakage between users or properties | Per-session state, tenant-scoped queries/indexes/caches, authorization tests, and audit logs |
| Sensitive booking or guest data exposure | Data classification, minimization, redaction, retention rules, access control, and provider governance |
| Index/model updates degrade answers | Versioned prompts/models/indexes, offline evaluation, canary rollout, and rollback |
| Full reloads and reindexing become slow | SQL aggregation, incremental jobs, debouncing, profiling, caching, and capacity tests |
| External service outages | Timeouts, bounded retries, readiness behavior, degraded modes, queues, and runbooks |
| Forecasts are treated as facts | Backtesting, uncertainty intervals, assumptions, model monitoring, and clear presentation |
| Advanced features create unbounded scope | Require user evidence, measurable hypotheses, dependency checks, and explicit phase entry/exit reviews |

## 9. Delivery workflow and definition of done

### Issue organization

Create GitHub issues from checklist items using:

- **Priority:** `priority/p0`, `priority/p1`, `priority/p2`
- **Release:** `release/v0.1` through `release/v1.0`
- **Area:** `area/api`, `area/analytics`, `area/rag`, `area/frontend`, `area/data`, `area/security`, `area/ops`
- **Type:** `type/feature`, `type/improvement`, `type/update`, `type/research`

Use an Architecture Decision Record (ADR) before changing authentication, tenancy, vector storage, background-job infrastructure, or model-provider architecture.

### Definition of done

A roadmap item is complete only when:

1. Acceptance criteria and relevant documentation are updated.
2. Unit/integration tests and CI checks pass; security-sensitive paths include negative tests.
3. Analytics changes pass golden-data checks; RAG changes record evaluation results (offline/proxy results labelled as such; quality thresholds stay PROPOSED until owner-approved — D4).
4. Configuration, migration, observability, and rollback impacts are addressed.
5. User-facing changes include accessible loading, empty, error, and success states.
6. No secrets or unnecessary personal data enter logs, test fixtures, evaluation data, or commits.

Passing these checks does not flip a deferred enforcement flag or turn a
PROPOSED number into an approved one (D1–D8).

### Review cadence

- **Per pull request:** correctness, security, tests, and documentation.
- **Per release:** demo the exit criteria and compare evaluation/performance results with the previous release.
- **Monthly:** reprioritize P1/P2 work from user feedback, incidents, and measured product value.
- **Quarterly:** review the roadmap, SLOs, data governance, model/provider costs, and extension candidates.

## 10. Recommended first issues

1. Add environment-based settings, `.env.example`, secret-safe configuration, and restricted CORS.
2. Correct dependency declarations and select/pin the supported Python toolchain.
3. Introduce API schemas, safe errors, request limits, and proper health/readiness responses.
4. Replace startup/global lifecycle assumptions with explicit application and listener lifecycle management.
5. Add migrations, deterministic seed data, and a one-command local bootstrap.
6. Add golden analytics fixtures and extract one shared metric layer.
7. Add pytest, linting, type checks, coverage, and CI.
8. Isolate chat sessions and add API/session regression tests.
9. Build the first reviewed RAG evaluation set and record the current baseline.
10. Prototype citations and provenance, then reassess retrieval improvements using measured results.

These ten items establish the foundation required for reliable feature growth without locking the project into premature infrastructure or model choices.
