# Data management: development generation vs production ingestion

This document explains the two ways booking rows can enter the database, why
they are kept separate, and how the development-only path is gated.

## 1. Two distinct paths

| Path | Purpose | Where it runs | Default |
|---|---|---|---|
| Alembic migrations (`alembic upgrade head`) | Define/change the `hotel_bookings` schema (columns, CHECK constraints, indexes). | Deployment / setup, once per schema change. | Always available. |
| Seeded CSV / CSV import (`python backend/seed.py [--csv PATH] [--dry-run] [--truncate]`) | Load **real, validated** booking rows from a CSV file. This is the production ingestion path. | Operator CLI, database-side transaction with batch inserts. | Available from a checkout. |
| `POST /api/v1/generate-data` | Insert **one random, synthetic** row for local demos and manual testing. | HTTP endpoint, development only. | **Disabled.** |

Synthetic rows are invented values (random hotel, dates, ADR and stay lengths).
They are useful for exercising the `LISTEN`/`NOTIFY` rebuild flow locally, but
they are not evidence and must never be mixed into a real analytics dataset.
Production data arrives through the migration + CSV path, where every row is
mapped to known columns, validated against the model's constraints, and
inserted in a single transaction. `--dry-run` validates and reports counts
without writing; `--truncate` is explicitly opt-in and logged as a warning.

The HTTP generator keeps its `/generate-data` path for backwards compatibility,
but its handler is now named `generate_synthetic_record` to make its nature
explicit. **Do not use it for production ingestion.** The HTTP CSV import
endpoints (`/api/v1/imports/preview`, `/api/v1/imports`,
`/api/v1/imports/{import_id}`, `/api/v1/imports/{import_id}/rollback`) ship with
validation, duplicate detection, dry runs, history and rollback; they apply the
same validation and mutation authorization rules described below.

## 2. Enabling synthetic generation locally

The flag defaults to false, so every deployment is safe without configuration:

```bash
# local .env only; never commit a .env with real values
SYNTHETIC_DATA_ENABLED=true
```

With the flag off, `POST /api/v1/generate-data` returns HTTP `403` with the
fixed detail `Synthetic data generation is disabled`, before any database work
happens. Turning it on does **not** make the endpoint public: a role check is
still enforced.

## 3. Provisional role gate

`MUTATION_REQUIRED_ROLE` (default `administrator`) is compared against the
`X-User-Role` request header, case-insensitively and as an exact match. Missing,
empty, or non-matching roles receive HTTP `403` with a generic detail. The
response never includes the configured role name, environment values, exception
text, or connection details.

For a local demo:

```bash
curl -X POST http://localhost:8000/api/v1/generate-data \
  -H "X-User-Role: administrator"
```

> **TODO (D1):** `X-User-Role` is a *temporary* placeholder. The approved
> authorization decision ([ADR-0002](adr/0002-authorization-and-roles.md), D2)
> is to derive viewer/analyst/administrator roles from verified identity claims
> (OIDC/OAuth2 groups or a local subject-to-role mapping), never from
> client-supplied request fields. Replace this header check with the central
> authorization layer once verified identity exists (D1), and extend it to every
> mutation and shared-object endpoint. Until then, treat this as
> deny-by-default protection, not authentication.

The browser frontend is not configured to send custom identity headers. The
backend CORS policy allows `GET/POST/PUT/PATCH/DELETE` and the `Content-Type`,
`Authorization`, `X-User-ID`, `X-User-Role` and `X-Trace-ID` headers from
configured origins, so this endpoint is intended for CLI/local use until verified
identity (D1) exists.

## 4. Why mutations are deny-by-default

Mutation endpoints change stored data or shared state and are the highest-risk
surface in the prototype. Deny-by-default means a request is rejected unless it
explicitly satisfies every gate:

- an unknown, missing, or malformed role fails closed instead of granting
  access by accident;
- a newly added mutation endpoint is safe until it is deliberately wired into
  the authorization layer, rather than being open until someone remembers to
  close it;
- configuration mistakes (for example an unset role) cannot silently expose a
  write path, and errors reveal nothing that helps an attacker.

This matches the roadmap's least-privilege principle and the approved role
matrix in ADR-0002 (D2): anonymous callers are denied all protected endpoints, while
health/liveness stays public. Negative tests for denied roles and for
information leakage accompany the enabled/disabled paths in
`tests/test_data_management.py`.

## 5. Listener and index rebuilds

Inserting a row (by any path) can trigger the `LISTEN new_data` notification
flow. That flow is unchanged by the authorization work: the debouncer coalesces
notifications into one batch, `apply_notification_batch()` performs exactly one
insight update, and rebuild failures are logged without killing the listener.
The gate only decides whether a synthetic row may be inserted; it does not
alter notification, debouncing, or index-rebuild behavior.
