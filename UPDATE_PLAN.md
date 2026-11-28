# Review findings and update plan (2026-11-27)

> **Status:** U0, U1 and U2 completed and independently reviewed (2026-11-28).
> The findings below are the original review record; resolved items are marked as such in §4.
> **Scope:** Full repository review: 31 backend modules, 4 migrations, frontend, evals, tests, CI,
> configuration, ADRs and operational docs. Four independent reviews plus a live verification run.
> **Relationship to `ROADMAP.md`:** The original 53-item roadmap is **not** rewritten here. This plan
> supersedes its status claims and tracks the work needed to make them true. All eight owner decisions
> in `DECISIONS.md` remain in force; nothing here enables a deferred control.
>
> **Progress:** U0 (correctness/security/docs), U1 (ownership, abuse, verification integrity,
> dependency-modernization) and U2 (eval gate, staged drills, Compose hardening, doc refresh) are
> complete: 715 tests pass with 5 optional skips, lint/format/mypy are clean and `pip-audit`
> reports no known vulnerabilities. F7–F24, F26, F28–F34, F36–F40 and the F6/F13/F25 defects are
> resolved; F1–F5 and F17 were fixed with additional regression tests. U2 landed an opt-in nightly
> real-Ollama eval gate (no result measured; thresholds still PROPOSED under D4), staged manual
> drill scripts with empty evidence directories (no drill has passed or been recorded), and Compose
> hardening. No owner decision was reopened and no enforcement flag was flipped.

## 1. Executive summary

The repository is substantially built and well tested at the helper/unit level, but the headline
claim in `README.md:11` — "All 53 roadmap items are implemented and verified" — is not supported:

- **Correctness defects exist in the primary /ask path:** the answer can be generated from different
  documents than the ones gated and cited, and follow-up retrieval is driven by the answer text
  rather than a standalone question.
- **Session ownership is not enforced in `/ask`:** any caller who knows a session id can read and
  poison another user's conversation. This contradicts the roadmap's isolation exit criterion.
- **Security flags can be enabled in an unsafe combination:** `AUTHORIZATION_ENFORCED=true` with
  `AUTH_ENABLED=false` takes roles from the spoofable `X-User-Role` header, despite config comments
  claiming fail-closed behavior.
- **Documented controls are declarations, not enforcement:** export allowlists are bypassed,
  `secret_policy()`/retention/TLS/backups have no runtime call sites, and the approved role matrix is
  not wired to object ownership.
- **Quality gates are configured but not met:** coverage `fail_under=80` is never applied in CI;
  Recall@5, grounded-answer and refusal scores are `null` / `not_measured`; the ≥99.9% SLO is a
  PROPOSED number (D4), not a monitored one.
- **CI can go green with zero database assertions:** the integration fixture skips on *any*
  connection error, and migrations are never applied in tests.
- **Documentation has drifted:** migration rollback docs say head is `0001` (actual `0004`), several
  ADR bodies still ask questions already decided, and `.env.example` defaults `RAG_ENABLED=true`
  contrary to the documented analytics-only bootstrap.

Counts by severity: **3 Critical**, **12 High**, **24 Medium**, **1 Low** (40 findings total).
Findings that merely
repeat a recorded deferral (D1–D8) are tracked in §4 Phase U3 as *decision-bound backlog*, not
counted as bugs.

## 2. Findings register

### 2.1 RAG and analytics correctness

| ID | Sev | Evidence | Problem / impact | Minimum fix |
|---|---|---|---|---|
| F1 | **Critical** | `backend/rag.py:877-890` | `/ask` gates and cites retrieval result A, but `create_retrieval_chain()` overwrites the supplied `context` with its own retriever's result B. The gate, the answer and the citations can refer to different evidence; wrong period/filter provenance may be attached to numeric claims. | Single retrieval path: use `create_stuff_documents_chain` with the gated `insights_text`, or build citations from `result["context"]`. Add a test where the two retrievers return different documents. |
| F2 | High | `backend/rag.py:395-413,853,874` | The answer prompt is also passed to `create_history_aware_retriever`; its "answer using ONLY context / exact refusal text" output becomes the search query on every follow-up (`chat_history` is always non-empty in `/ask`). Valid questions can be refused or retrieve irrelevant docs. | Add a dedicated standalone-question prompt (`{chat_history}`, `{input}`, "Standalone question:") for the history-aware retriever. |
| F3 | High | `backend/rag.py:851-853,873-874,901-905`; `backend/sessions.py:324-343,375-418` | `get_or_create` and session deletion take no owner; `add_message`/`get_history` accept an optional owner but `/ask` omits it. Caller B can pass A's `session_id`, read A's history through the answer, append messages, refresh TTL, or delete it. Sessions created via `/ask` are owned by `anonymous`, so they never appear in `/conversations`. | Resolve owner from the same identity source as `/conversations`; return 404 for foreign sessions; key sessions by `(tenant, owner, id)`; apply to `/ask` and `DELETE /sessions/{id}`. |
| F4 | High | `backend/observability.py:283-296,308-324,394-400` | Histogram `observe()` increments only the first matching bucket then `+Inf`, with `break`. Prometheus buckets must be cumulative; `histogram_quantile` and all latency alerts/dashboards are wrong. | Increment every bucket from the matching index through the end. Add a spec-level test over all `le` values. |
| F5 | High | `backend/config.py:168-173`; `backend/migrations/env.py:51`; `backend/data_gen.py:123` | DB URL is built with a raw f-string. Passwords containing `@ / : # ?` misparse and every SQLAlchemy/Alembic path fails to connect (the LISTEN path uses discrete kwargs and masks it). | Use `sqlalchemy.engine.URL.create(...)` or `quote_plus` for user/password; add a special-character password test. |
| F6 | High | `backend/export.py:54,167-172`; `backend/repository.py:27-41`; `backend/data_protection.py:185-227,493-506`; `backend/chat_sources.py:39` | Row-level CSV/HTML exports and source inspection include `adr` and `revenue`, which the approved policy marks `SENSITIVE, exportable=False, redaction=ROUND`. `data_protection.exportable_columns()` has **zero** production call sites. | Intersect export columns with `exportable_columns()` and apply `redact_record`, **or** obtain a new owner decision amending D7. Do not leave the two contracts divergent. |
| F7 | Medium | `backend/metrics.py:76-80,227-231`; `backend/repository.py:429-437`; `backend/metric_definitions.py:129-132` | Pandas stay averages exclude NaN week/weekend values while SQL coalesces them to 0 first; `week + weekend != total` and dashboard/SQL figures disagree. | Write the zero-filled arrays back in `prepare_bookings` (or `.fillna(0)` before `.mean()`) and align the SQL twin and dictionary. |
| F8 | Medium | `backend/repository.py:175-180`; callers `backend/analytics.py:285`, `backend/export.py:170`, `backend/main.py:185`, `backend/rag.py:646` | `fetch_filtered_bookings` has no `LIMIT`; the 1,000-row export cap trims only rendered output. Every analytics/export/index read materializes the whole filtered table. | Add a paginated/limited variant for row-level consumers; route chart/KPI paths through existing SQL aggregation builders. |
| F9 | Medium | `backend/rag.py:643-653,656-701,730-748` | `_incremental_update` always recomputes with `active_filters=None`; a NOTIFY after a filtered rebuild merges unfiltered documents, silently widening indexed scope and poisoning citations. | Thread `active_filters` into incremental updates; fall back to a filtered full rebuild when it cannot be applied consistently. |
| F10 | Medium | `backend/data_gen.py:200-268,271-283` | The listener wraps the whole `while` loop in one `try`; any transient poll/connection error exits the thread permanently, with no watchdog. Cache invalidation and insight updates stop until restart while `/ask` serves a stale index. | Per-iteration try/except plus reconnect with bounded backoff; expose listener state in health/metrics. |
| F11 | Medium | `backend/imports.py:494-506,557-576` | Rollback counts `len(batch)` instead of `result.rowcount`, over-reporting deletions when rows were already removed; the history lock is held across the DB call. | Use `rowcount`, release the lock around I/O and re-check state after reacquiring. |
| F12 | Medium | `backend/rag.py:849`; suspected `backend/data_gen.py:76-87`; `backend/analytics.py:103-116` | `/ask` checks only `qa_chain`, not `is_ready()`, so a corrupted index at runtime still serves answers while readiness is 503; a continuous NOTIFY stream can starve debounce flushing; bool Plotly binary arrays are not decoded. | Gate `/ask` on readiness; bound debounce by max wait; decode `dtype:"bool"` buffers. |

### 2.2 Security and enforcement wiring

| ID | Sev | Evidence | Problem / impact | Minimum fix |
|---|---|---|---|---|
| F13 | **Critical** | `backend/authorization.py:290-304`; `backend/config.py:369-375`; `backend/main.py:293-305` | With `AUTHORIZATION_ENFORCED=true` and `AUTH_ENABLED=false`, the guard resolves role from `X-User-Role`; an attacker sends `administrator` and gains export/rollback/feedback-review permissions. Config comments claim the combination "fails closed". Existing guard tests cover viewer-default denial only, not this escalation. | Refuse to start (or return 503) when enforcement is on without verified identity; never read `X-User-Role` while the guard is active; add an escalation regression test. |
| F14 | High | `backend/main.py:293-305`; `backend/views.py:70-73,122-129,181-183,234-247`; `backend/sessions.py:82-85,416,447-478`; `backend/feedback.py:185-187,331-351`; `docs/AUTHORIZATION.md:147-175` | The approved "owner or administrator" rule is unwired: handlers still compare the client-supplied `X-User-ID` to stored owners. `PUT/DELETE /views/{id}`, share, conversation rename and feedback deletion can target another user's objects, even with verified auth on. | Pass `principal.caller_id` into handlers; call `authorization.enforce(..., resource_owner=..., caller_id=...)`; ignore `X-User-ID` for decisions when auth is enabled. |
| F15 | Medium | `backend/main.py:234-239`; `backend/abuse.py:83-102`; `backend/rag.py:847-869` | Rate limits and token quotas are keyed by spoofable `X-User-ID`; rotating the header resets budgets even in verified-auth mode. | Key on verified `subject` when available; header/host only as explicit unauthenticated fallback. |
| F16 | Medium | `backend/main.py:256-275` | Body-size limit reads `Content-Length` only; chunked/length-less bodies bypass the 1 MiB check on JSON routes. | Enforce on streamed bytes at the ASGI layer. |
| F17 | Medium | `backend/rag.py:869-871`; `backend/main.py:572-579`; `docs/ABUSE_CONTROLS.md:74-76` | Quota denial returns HTTP 200 "refused"; the documented 429 `quota_exceeded` response is dead code outside tests. Monitoring/clients cannot detect quota exhaustion. | Pick one contract; recommended: return the unified 429 while still recording the refusal. |
| F18 | Medium | `backend/abuse.py:46-57` (call sites only in `views.py`, `imports.py`, `feedback.py`, `data_gen.py`) | No audit events for `export`, `ask`, conversation/session mutations or any 401/403 denial. | Add allowlisted actions and emit identifier-only audit lines for egress, chat mutations and denials. |
| F19 | Medium | `backend/config.py:178-183`; `backend/data_protection.py:660-716`; `.env.example:9` | `secret_policy()` is never invoked; only `"changeme"` is rejected, so `your_database_password` passes startup validation. | Validate secrets with `secret_policy()` at startup; reject placeholder patterns and missing required secrets. |
| F20 | Medium | `backend/main.py:358-374`; `README.md:409-412`; `docs/DATA_MANAGEMENT.md:65-67` | Docs claim only `GET/POST/DELETE` with `Content-Type`; code allows `GET/POST/PUT/PATCH/DELETE` and `Authorization`, `X-User-ID`, `X-User-Role`, `X-Trace-ID`. The code is safer, but the documented security posture is wrong. | Align docs with code, or tighten code to the documented minimum. |
| F21 | Medium | `backend/config.py:65-77,421-439`; `backend/identity.py:219-222`; `backend/route_guards.py:43-56` | `AUTH_OPTIONAL_PATHS` is validated but inert; guards use a hardcoded public set. Operators cannot configure public paths. | Wire it into both guards or remove the setting and docs. |
| F22 | Medium | `migrations/versions/0004_tenant_scope.py`; `backend/models.py:20-68`; `backend/repository.py:27-41,79-152` | Migration 0004 adds tenant columns/index that the ORM model and repository never use; `Base.metadata` diverges from the live schema and future autogenerate will try to drop them. | Sync the model or explicitly mark 0004 as provisional schema prep (D3), and correct the roadmap claim. |
| F23 | Medium | `backend/rag.py:329-379`; `backend/config.py:257-278` | **Resolved in U1.4:** timeout/retries had no runtime effect; `/ask` could hang on an unresponsive Ollama host. Embedding dimensions remain metadata-only by design. | Timeout is forwarded via `client_kwargs["timeout"]` and retries are bounded at `/ask` with the pinned `langchain_ollama==1.2.0`. |
| F24 | Medium | `backend/main.py:225-228,229-250,278-323` | Rate limiting runs *inside* the auth/tenant guards, so rejected/forged auth requests consume no quota — a JWKS-fetch amplification path once D1 lands. | Coarse IP limit before identity resolution, finer subject limit after. |

### 2.3 Verification integrity, CI and tooling

| ID | Sev | Evidence | Problem / impact | Minimum fix |
|---|---|---|---|---|
| F25 | **Critical** | `README.md:11`; `ROADMAP.md:189-203`; `DECISIONS.md:21-33`; `tests/test_tenancy.py:263-267,319-332`; `tests/test_data_protection.py:227-240` | All Phase 4 items are `[x]` although tests and the decision record assert the controls are scaffolds/flags-off. Tests lock in the incompleteness while the README claims completion. | Split checklist into "scaffold present" vs "control enforced"; change README status line; keep Phase 4 boxes open where enforcement is deferred. |
| F26 | High | `pyproject.toml:101-109`; `.github/workflows/ci.yml:69-74`; `README.md:617-621` | `fail_under=80` is configured but CI deliberately runs `pytest` without `--cov`; the target has never been met and no number is published. | Publish coverage in CI now; enforce `--cov-fail-under=80` only once genuinely reached. |
| F27 | High | `evals/results/v1_initial.json:76-85`; `evals/v1/eval_set.jsonl:1-91`; `evals/evaluate.py:114-115`; `tests/test_eval_set.py:89-90`; `ROADMAP.md:151,253-256` | All three RAG quality thresholds are `null`/`not_measured`; only a token-overlap proxy with oracle metadata exists. The eval set's `review_status:"reviewed"` is a self-declared string, not human sign-off. | Nightly opt-in real-Ollama eval job with gated thresholds; rename the field to `mechanical_check_passed` plus a signed review record; keep numbers PROPOSED per D4 until owner approval. |
| F28 | High | `tests/integration/conftest.py:45-62`; `.github/workflows/ci.yml:84-100,119-120` | The DB fixture skips on *any* exception from `create_engine`/`connect`, so bad credentials or a dead service produce skips, not failures; CI can be green with zero DB assertions. | Fail when `TEST_DATABASE_URL` is set and connection fails; skip only when unset; assert an expected executed-test count. |
| F29 | High | `tests/integration/conftest.py:64-68`; `tests/test_data_performance.py:240-270` | Integration tests use `Base.metadata.create_all`, never Alembic; 0001/0003/0004 have no execution test and no upgrade/downgrade runs on PostgreSQL. | Run `alembic upgrade head`, insert a row, `alembic downgrade base`, assert schema state. |
| F30 | High | `ROADMAP.md:208,260`; `tests/test_resilience_docs.py:1-5,30-86`; `tests/test_capacity_plan.py:1-6,31-190` | Backup/restore, rollback and load-test exit criteria are satisfied by doc-string assertions; no dump/restore, downgrade or fault injection is executed. | Add staged drill scripts and recorded evidence; gate the claims on those records, not on markdown text. |
| F31 | Medium | `requirements.lock.txt:1-11`; `.github/workflows/ci.yml:138-144`; `pyproject.toml:16-23` | The "lock" contains exactly the 17 direct pins; `pip-audit` sees only those. Dev tools use `>=` floors and drift (local runs used pytest 9.2.0, Ruff 0.17.6). | Compile a full transitive lock (with hashes), pin dev tools in CI, add a lock-freshness check. |
| F32 | Medium | `.env.example:96`; `docker-compose.yml:28-34,78-86`; `README.md:115-125,152-163` | `.env.example` sets `RAG_ENABLED=true`, but Compose's analytics-only default assumes `${RAG_ENABLED:-false}`; `cp .env.example .env && docker compose up` enables RAG without the Ollama profile and startup fails. DB user/name lack `:?` guards; Ollama has no healthcheck. | Default `RAG_ENABLED=false` in `.env.example`, add `:?` guards, Ollama healthcheck and conditional `depends_on`. |
| F33 | Medium | `tests/test_scaleout_docs.py:102-105,115-123`; `tests/test_capacity_plan.py:156-190`; `tests/test_usability.py:1-6,160-240` | Tautologies: a missing ADR makes a test pass; a test parses its own source; "accessibility checks" are AST/string inspections with no real interaction. | Make required artifacts mandatory, delete self-inspection, drive AppTest interactions for a11y. |
| F34 | Low | Live run in this environment: Python 3.14.8, Ruff 0.17.6, `pyproject.toml:12` | `python -m pytest` fails (`sqlalchemy` missing), `ruff format --check` reports 3 files needing reformat, `mypy` is not installed. The earlier "clean" result is not reproducible on the default interpreter. | Use the pinned 3.11 environment (`.python-version`) for all verification; pin dev tools so formatting does not drift. |

### 2.4 Documentation drift (no code change required)

| ID | Sev | Evidence | Stale text / correction |
|---|---|---|---|
| F35 | High | `ROADMAP.md:189-203,208-210,259` | Phase 4 items marked `[x]` for identity, enforcement, tenant scoping, TLS/secrets, durable jobs, load tests and 99.9% SLO. Mark as scaffold/policy/proposed; remove "monitored" for the SLO (D1–D8). |
| F36 | Medium | `README.md:11,249-260,300-301` | "All 53 implemented and verified"; API table omits `/compare`, `/export`, `/imports`, `/views`, `/conversations`, `/feedback`, `/auth/me`, `/chat-sources`; sessions claim never persisted although `CHAT_SESSION_PERSISTENCE_PATH` exists. |
| F37 | Medium | `docs/adr/0002:76-85`, `0003:27,47-48,63-73`, `0004:15,29-32,57-59`, `0005:72`, `0006:32,51-54` | Bodies still ask for sign-off or call decided defaults "proposed". Align bodies with the accepted statuses and D1–D8; note `RETRIEVAL_K` is `RAG_RETRIEVAL_K`. |
| F38 | Medium | `docs/resilience/migration-rollback.md:14,35,66`, `docs/resilience/backup-and-restore.md:175`, `docs/DATA_MANAGEMENT.md:24-26`, `docs/CHAT_SOURCES.md:37-47` | Rollback docs say head `0001` (actual `0004`) and list only `0001` indexes; CSV import called "planned"; chat-sources router called "not registered". |
| F39 | Medium | `DECISIONS.md:163`; `docs/capacity/FAILURE_INJECTION.md:162-164`; `docs/CACHING.md:71-88` | "Token quota not wired into /ask" is false (it is wired at `rag.py:869`); cache invalidation hooks are already wired in `data_gen.py`/`imports.py`. Fix both stale "known gaps". |
| F40 | Medium | `.env.example:20-21,88-90`; `docs/AUTHENTICATION.md:82-85`; `docs/AUTHORIZATION.md:198-201` | TODOs saying "until ADR-0002 is signed off"; the matrix is approved — the blocker is verified identity (D1). Reword accordingly. |

## 3. What is verified and must not regress

The reviews found these areas genuinely sound: shared metric layer and golden-fixture analytics
agreement; filter/contract SQL shape and null handling (outside F7); session TTL/bounded history
tests; unified error contract, request IDs and liveness/readiness; safety refusal before retrieval;
fail-closed identity/authorization seams in their default (off) state; atomic index swap, lock
timeout and debounce; in-process job queue semantics; import validation/duplicate detection; cache
TTL/LRU/key canonicalization; rate-limit config validation; CI job structure and full-history secret
scan. Keep these tests green while fixing the findings above.

## 4. Update roadmap

Priorities: **U0** = correctness/security defects and false status claims (do first);
**U1** = verification integrity while U0 work lands; **U2** = operational/UX polish;
**U3** = decision-bound backlog (no work without a new owner decision).

### Phase U0 — Correctness and truthful status (P0, target 1–2 weeks)

**Phase status: COMPLETE (2026-11-28).** All rows below landed with regression tests; documentation
status claims were corrected without enabling a deferred control.

| ID | Task | Covers | Acceptance criteria |
|---|---|---|---|
| U0.1 | Unify RAG retrieval/gating/citations and add a dedicated history-aware standalone-question prompt. | F1, F2 | A test with two different retrieval results shows answer, gate and citations use the same documents; follow-up questions produce a standalone query; golden eval cases still pass. |
| U0.2 | Enforce session ownership in `/ask` and session deletion; key sessions by verified owner. | F3, F14 | Cross-user session access returns 404 with guards on; sessions created via `/ask` appear in `/conversations` for their owner; no history leak. |
| U0.3 | Make Prometheus histogram buckets cumulative; percent-encode DB credentials. | F4, F5 | Bucket values are monotonic and `histogram_quantile` matches hand-computed quantiles; a password containing `@/:?#` connects successfully. |
| U0.4 | Apply the approved data-protection allowlist to exports/source inspection (or record an owner amendment). | F6 | `adr`/`revenue` never appear in row-level CSV/HTML or chat sources; `exportable_columns()` is called in production code. |
| U0.5 | Make enforcement flags safe: enforcement without verified identity fails closed; ignore `X-User-Role` when the guard is active. | F13 | Negative test: `AUTHORIZATION_ENFORCED=true, AUTH_ENABLED=false` + `X-User-Role: administrator` cannot reach any admin/export route. |
| U0.6 | Correct status claims in `README.md`, `ROADMAP.md` §§2/5/7/9, ADR bodies, resilience/docs drift and `.env.example` defaults. | F25, F32, F35–F40 | No file says Phase 4 controls are enforced or quality numbers measured; rollback docs name head `0004`; bootstrap command works from a clean `.env`. |
| U0.7 | Pin dev tooling to the 3.11 toolchain and re-run full verification. | F31, F34 | `ruff check`, `ruff format --check`, `mypy backend` and full pytest pass in a clean 3.11 venv; commands documented in README. |

**Exit gate:** all U0 acceptance criteria pass; no new warnings; no decision flags flipped.

### Phase U1 — Ownership, abuse and verification integrity (P0/P1, target 2–4 weeks, after U0)

**Phase status: COMPLETE (2026-11-28).** Ownership checks, abuse keys, body limits, audit events and
startup secret validation are wired; CI integrity and the full hashed dependency lock are in place,
with a clean `pip-audit`. Enforcement flags remain off by owner decision.

| ID | Task | Covers | Acceptance criteria |
|---|---|---|---|
| U1.1 | Wire object ownership to `principal.caller_id` in views/sessions/feedback; keep header only as provisional fallback. | F14 | Owner and admin can mutate; another verified user gets 404/403; negative tests for each object type. |
| U1.2 | Verified-subject abuse keys, streamed body-size limit, 429 quota contract, audit for egress/chat/denials. | F15–F18, F24 | Rotating `X-User-ID` does not reset budgets; chunked oversized bodies get 413; quota returns 429; audit lines exist for export/ask/denials with no raw identifiers. |
| U1.3 | Startup secret validation via `secret_policy()`; align CORS docs; wire or remove `AUTH_OPTIONAL_PATHS`. | F19–F21 | Placeholder password fails startup; docs match code; either custom public paths work or the setting is gone. |
| U1.4 | Analytics/index/ops fixes: null stay metric, paginated row reads, filtered incremental updates, listener reconnect, rollback `rowcount`, 0004 model sync or provisional label, Ollama timeout/retries, `/ask` readiness gate. | F7–F12, F22, F23 | SQL/Pandas agree on stay metrics; no unbounded row reads; NOTIFY cannot widen a filtered index; listener survives a dropped connection; migration/model drift test passes. |
| U1.5 | CI integrity: fail on DB connection error when URL is set; apply Alembic up/down in integration tests; publish coverage artifact; remove tautological and doc-string-only tests (including those that merely assert backup/capability wording); add real AppTest interactions. | F26, F28–F30, F33 | CI cannot be green with skipped DB tests; migrations execute on PostgreSQL; coverage number visible; accessibility tests exercise a real workflow; no doc-text test counts as drill evidence. |
| U1.6 | Full transitive lock with hashes, dev-tool pins, lock-freshness CI check, `pip-audit` on the full lock. | F31 | Clean checkout installs reproducibly; audit covers transitive dependencies. |

**Exit gate:** negative tests pass with opt-in guards enabled on a disposable stack; coverage target met or explicitly recorded as unmet; no deferred flag enabled.

### Phase U2 — Evaluated quality and operational evidence (P1, target 1–2 months, after U1)

**Phase status: COMPLETE (2026-11-28) for the staged work only.** The opt-in nightly evaluation job,
manual drill scripts with empty evidence directories and Compose hardening have landed, and this
U2.4 doc refresh aligns status with code. No measured quality score exists, no drill has passed or
been recorded, and every threshold stays PROPOSED (D4).

| ID | Task | Covers | Acceptance criteria |
|---|---|---|---|
| U2.1 | Nightly opt-in real-Ollama eval job; record Recall@5, grounding and refusal scores; independent safety labels; signed review record. | F27 | Results file no longer `not_measured`; thresholds remain **PROPOSED** until owner approves (D4); no proxy result presented as real-embedding evidence. **Delivered (staged only):** opt-in nightly job and `model_eval.template.json` still `not_measured`; no score has been measured here. |
| U2.2 | After U1.5 retires the doc-string-only F30 assertions, run staged backup/restore, migration rollback and fault-injection drills with recorded evidence; execute capacity scenarios on a disposable stack. | F30 | Evidence files committed; exit criteria gated on drill records, not markdown assertions; SLO numbers still PROPOSED. **Delivered (staged only):** manual drill workflow and scripts with empty evidence directories; no drill has been run, passed or recorded, so the evidence-based criterion remains unmet. |
| U2.3 | Compose hardening: `RAG_ENABLED=false` default, DB `:?` guards, Ollama healthcheck, backend dependency, frontend dependency pins from lock. | F32 | Analytics-only and RAG profiles both bootstrap from documented commands; no startup race. |
| U2.4 | Refresh `DECISIONS.md` implementation-prerequisite list and ADR index once U0–U2 land; record any new decision via ADR. | F35–F40 | Docs describe code as it exists; every deferral still linked to its decision. |

**Exit gate (not yet met):** an evidence-backed quality report and human-reviewed drill records do not
exist yet; the staged gate/scripts are infrastructure only. Owner review is still required before any
PROPOSED threshold becomes an approved target.

### Phase U3 — Decision-bound backlog (tracking only — no work without a new owner decision)

| Ref | Deferred item | Governing decision | What would be required to reopen |
|---|---|---|---|
| D1 | Real OIDC/JWKS verification, IdP values, MFA scope | OIDC deferred; `AUTH_ENABLED=false` | JWT library + issuer/audience/client/JWKS config + negative tests on a disposable stack; then flip `AUTH_ENABLED`. |
| D2 | Enforce viewer/analyst/admin matrix | Matrix approved, enforcement off | D1 verified identity first, then U0.5/U1.1 complete + negative tests before flipping `AUTHORIZATION_ENFORCED`. |
| D3 | Multi-tenant scoping | Single-tenant v1 | New ADR + scoped queries/cache/index/conversations/exports + cross-tenant tests; then flip `TENANT_ISOLATION_ENFORCED`. |
| D4 | Approve SLO/capacity numbers | All numbers PROPOSED | Measured load/SLO runs, observation window, named owner, owner approval. |
| D5 | Remote model providers | Ollama only | New/superseding ADR + governance, redaction and evaluation evidence. |
| D6 | Scale-out (vector DB, replicas, object storage) | No scale-out for v1 | Gate 0 + relevant Gate 1–4 evidence + superseding ADR. |
| D7 | Implement retention/TLS/secrets/backups | Policy approved, implementation pending | Vendor/key/owner inputs + secret manager, TLS, encrypted backups, deletion job, legal hold, ingestion column. |
| D8 | Durable broker and workers | In-process boundary for v1 | Volume/SLO inputs; at-least-once, idempotency, bounded backoff, dead-letter owner. |

## 5. Definition of done for this plan

1. Each item has a behavioural or evidence-based test; doc-string-only assertions are not sufficient.
2. Security-sensitive changes include negative tests with the opt-in flags **enabled** on a disposable stack.
3. Verification is performed in the pinned Python 3.11 environment:
   `python -m ruff check .`, `python -m ruff format --check .`, `python -m mypy backend`,
   `python -m pytest -q`, plus the PostgreSQL integration job with `TEST_DATABASE_URL` set.
4. No decision flag is flipped and no PROPOSED number becomes approved without a recorded owner decision.
5. Documentation is updated in the same change as the code; stale ADR/roadmap claims are removed.
6. Commits are reviewed independently before being marked complete, consistent with the original roadmap workflow.

## 6. Recommended first ten issues

1. F1/F2 — single-source RAG retrieval and correct standalone-question prompt.
2. F3 — owner-scoped `/ask` and session deletion.
3. F13 — guard fails closed without verified identity; ignore `X-User-Role` when enabled.
4. F4/F5 — cumulative histogram buckets and URL-safe credentials.
5. F6 — apply the approved export allowlist (or record an owner amendment).
6. F25/F35 — correct `README.md:11` and `ROADMAP.md` Phase 4 status boxes.
7. F28/F29 — make DB integration failures real and exercise Alembic upgrade/downgrade.
8. F26/F31/F34 — publish coverage, pin tooling, verify on the 3.11 toolchain.
9. F7/F9 — Pandas/SQL stay parity and filtered incremental index updates.
10. F32 — fix the `.env.example` default so the documented bootstrap actually works.
