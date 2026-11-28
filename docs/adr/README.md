# Architecture Decision Records (ADRs)

This directory records architectural decisions for the Hotel RAG project. An
ADR is a short, durable note that captures the context, the decision, its
consequences, and the inputs that were needed to reach it.

[ROADMAP.md](../../ROADMAP.md) section 9 requires an ADR **before** changing
authentication, tenancy, vector storage, background-job infrastructure, or
model-provider architecture. When one of those areas is about to change, add a
new ADR (or update an existing one with a superseding record) first.

## Index

| ADR | Title | Status | Blocks implementation? |
|---|---|---|---|
| [0001](0001-authentication.md) | Authentication / OIDC-OAuth2 integration | proposed — deferred (2026-11-26); `AUTH_ENABLED=false` | Yes — `AUTH_ENABLED=true` |
| [0002](0002-authorization-and-roles.md) | Authorization and roles (viewer / analyst / admin) | matrix accepted / enforcement deferred | Yes — enforcement gated on D1 (matrix approved) |
| [0003](0003-tenant-isolation.md) | Tenant isolation and scoping | accepted single-tenant (multi-tenancy out of scope) | No — multi-tenancy out of scope for v1 |
| [0004](0004-vector-storage.md) | Vector storage (local FAISS vs dedicated vector DB) | accepted for v1 — local FAISS, no scale-out (D6), re-evaluation trigger | No (revisit when triggered) |
| [0005](0005-background-jobs.md) | Durable background jobs | accepted for v1 — in-process job boundary; durable broker deferred until volume/SLO inputs (D8, 2026-11-27) | No — no broker service approved under D8; any future durable-job change needs volume/SLO inputs and a new/superseding ADR |
| [0006](0006-model-provider-abstraction.md) | Model-provider abstraction | accepted for v1 — local Ollama only | No — remote providers not permitted |
| [0007](0007-dedicated-vector-search.md) | Dedicated vector search | proposed — not approved; no scale-out in v1 per D6 (2026-11-27) | No — no flip approved under D6; any future flip needs Gate evidence + a superseding ADR |
| [0008](0008-read-replicas.md) | Read replicas | proposed — not approved; no scale-out in v1 per D6 (2026-11-27) | No — no flip approved under D6; any future flip needs Gate evidence + a superseding ADR |
| [0009](0009-object-storage.md) | Object storage | proposed — not approved; no scale-out in v1 per D6 (2026-11-27) | No — no flip approved under D6; any future flip needs Gate evidence + a superseding ADR |
| [0010](0010-remote-model-providers.md) | Remote model providers | proposed — not approved; remote providers not permitted (D5) and no scale-out in v1 (D6, 2026-11-27) | No — no flip approved under D5/D6; any future flip needs Gate evidence + a superseding ADR |

The U0–U2 implementation tranche (correctness/security/CI fixes, opt-in nightly eval gate, staged
but unrun drills, Compose hardening) is tracked in `UPDATE_PLAN.md` and `README.md`. It changed no
ADR status above and flipped no deferred flag: no quality score has been measured, no drill has
passed, and all thresholds remain PROPOSED (D4).

## Status legend

- **proposed — requires decision:** The record describes a recommended default,
  but a named human owner must sign off before it is implemented. Do not start
  code changes in that area until the sign-off and the listed human inputs are
  recorded in the ADR.
- **proposed — not approved:** The recommendation is recorded but no flip is
  approved; for scale-out/remote providers, D6/D5 require gate evidence and a
  superseding ADR before implementation.
- **accepted:** The decision is in force for the stated release range. Changes
  that reverse it require a new, superseding ADR.
- **superseded:** A later ADR replaces this one. The old record is kept for
  history and must link to its replacement.

## What "requires decision" means

An ADR marked **requires decision** is not yet an approved design. It needs a
human owner (the product/engineering owner or their delegate) to:

1. Confirm or override the proposed default in the **Decision** section.
2. Supply the items listed under **Human input required** (for example IdP URLs,
   role matrices, SLOs, or an allowed-provider policy).
3. Record the sign-off date and owner in the ADR.

Until those steps happen, the corresponding control stays unenforced: the Phase 4
roadmap boxes record scaffolding or approved policy, not enforcement. These
records describe the current prototype as it exists in the repository; they do
not assert that any identity provider, secret store, vector database, queue, or
managed model provider is already deployed.
