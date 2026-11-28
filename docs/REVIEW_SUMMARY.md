# Review and verification summary (2026-11-28)

> **Scope:** Repository-wide review, defect remediation and verification of the `hotel-rag`
> project. This document is the consolidated record for the `update-v.01` pull request.
> **Companion documents:** [UPDATE_PLAN.md](../UPDATE_PLAN.md) (findings register and plan),
> [DECISIONS.md](../DECISIONS.md) (owner decisions D1–D8),
> [ROADMAP.md](../ROADMAP.md) (product roadmap).

## 1. What was reviewed

Four independent review passes plus live verification:

| Pass | Focus |
|---|---|
| Backend correctness | 31 backend modules and 4 Alembic revisions |
| Security wiring | opt-in guards, identity, authorization, tenancy, abuse, exports, secrets |
| Tests / CI / tooling | pytest suite, coverage, lock file, Docker/Compose, CI jobs |
| Documentation accuracy | roadmap claims, ADRs, runbooks, capacity/scale-out docs |

The review produced **40 findings**: 3 Critical, 12 High, 24 Medium, 1 Low. All are recorded in
`UPDATE_PLAN.md` §2 and have been resolved or explicitly left decision-bound.

## 2. Delivery commits

| Commit | Content |
|---|---|
| `244e520` | Findings register and update plan (`UPDATE_PLAN.md`) |
| `24818df` | U0: correctness, security and documentation fixes |
| `2ce3d7c` | U1: ownership, abuse, verification integrity and dependency modernization |
| `1ec271c` | U2: real-model eval gate, staged drills and Compose hardening |
| this branch | Consolidated review summary (this document) |

## 3. Fixes by phase

### U0 — correctness and truthful status

- `/ask` uses a single retrieval result for the evidence gate, generated answer and citations;
  the history-aware retriever uses a dedicated standalone-question prompt.
- Sessions are owner-scoped across `/ask`, `DELETE /sessions/{id}` and `/conversations`; a shared
  owner resolver prefers the verified subject and fails closed when auth is enabled.
- Prometheus histogram buckets are cumulative; database URLs percent-encode credentials.
- Row-level exports and `/chat-sources` derive their columns from the approved data-protection
  field classification (finding F6) and apply redaction; aggregate KPIs remain unchanged. D7
  approved retention values and protection requirements, not the export allowlist.
- `AUTHORIZATION_ENFORCED=true` with `AUTH_ENABLED=false` is rejected at startup and never grants
  a spoofed role.
- Quota exhaustion returns HTTP 429 with the unified error shape.
- Incremental index updates preserve active filters; NOTIFY-driven scope recovery fails closed
  when provenance is ambiguous.
- Roadmap, README, ADR bodies and operational docs no longer present deferred controls or
  unmeasured numbers as implemented.

### U1 — ownership, abuse, verification integrity and dependencies

- Saved views and feedback use the shared owner resolver; verified administrators retain override,
  foreign objects do not leak through spoofed headers.
- Abuse budgets key on the verified subject when available; a coarse IP limit runs before identity
  resolution; streamed body bytes are bounded; audit covers exports, chat, denials and mutations.
- Placeholder database passwords are rejected at startup; `AUTH_OPTIONAL_PATHS` is wired into both
  guards; CORS documentation matches the code.
- CI integration tests fail on database errors instead of silently skipping; Alembic upgrade/downgrade
  is exercised against a disposable PostgreSQL service; coverage is published (not gated without
  owner sign-off).
- `requirements.lock.txt` is a full, hashed, reproducible lock. The stack was modernized to
  LangChain 1.x, `langchain-ollama` 1.2.0 and current FastAPI/Starlette/Streamlit/Pillow versions,
  eliminating all known advisories **without** suppressing `pip-audit`.
- A first-message timestamp race in session metadata was fixed.

### U2 — evidence tooling and hardening

- Opt-in nightly real-Ollama evaluation harness with injectable embeddings/LLM/store, independent
  human-label support, `not_measured` template results and **PROPOSED** thresholds.
- Staged backup/restore, migration rollback, failure-injection and capacity drill scripts for
  disposable stacks, with typed confirmation, credential-safe output and timestamped evidence
  files. Evidence directories are intentionally empty (see §5).
- Compose hardening: analytics-only default, validated DB variables, Ollama healthcheck and optional
  profile dependency, frontend pins derived from the audited lock.

## 4. Verification

Run in the pinned Python 3.11 environment (`.venv/Scripts/python.exe`):

| Check | Result |
|---|---|
| `pytest -q` | **715 passed, 5 skipped** locally (DB/Alembic without `TEST_DATABASE_URL`; real-Ollama smoke without `OLLAMA_SMOKE=1`). CI runs the Alembic drill against a disposable PostgreSQL service. |
| `ruff check .` | All checks passed |
| `ruff format --check .` | 143 files already formatted |
| `mypy backend` | Success — no issues in 31 source files |
| `pip-audit -r requirements.lock.txt` | **No known vulnerabilities found** |
| Drill scripts | Bash `bash -n`, PowerShell parser and workflow YAML parse all pass |
| Coverage | ~89% measured; gate intentionally not enforced pending owner sign-off |

Every implementation batch (U0–U2) was reviewed by an independent reviewer. Reviews that found
issues were sent back for fixes and re-reviewed until they passed.

## 5. Decisions and residual risks

All eight owner decisions remain in force (D1 identity, D2 roles, D3 tenancy, D4 capacity/SLO,
D5 provider, D6 scale-out, D7 data protection, D8 jobs); no deferred control was enabled:

- `AUTH_ENABLED=false`, `AUTHORIZATION_ENFORCED=false`, `TENANT_ISOLATION_ENFORCED=false`.
- No real OIDC verifier or IdP configuration; `JWKSVerifier` still rejects every token.
- D4 SLO/capacity numbers and the three retrieval-quality thresholds remain **PROPOSED** and
  unmeasured; the nightly job produces evidence only when run against real Ollama.
- D7 retention/TLS/secret/backups remain approved policy, not implemented controls.
- D6 forbids scale-out, D8 keeps the in-process job boundary, D5 permits local Ollama only.
- The staged drills and real-model eval need actual runs before any evidence or SLO claim exists;
  the empty evidence directories are the only drill record in this tree.

## 6. Review checklist for this PR

- [x] Report accurately describes the delivered changes and verification results.
- [x] No new flag enablement, approved SLO number, fabricated measurement or drill evidence.
- [x] Cross-links to `UPDATE_PLAN.md`, `DECISIONS.md` and `ROADMAP.md` are correct.
- [x] The document can be merged independently of the code commits already on `main`.
