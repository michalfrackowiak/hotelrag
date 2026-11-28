# Resilience documentation

This directory collects the operational procedures that support the Phase 4
"Resilience" roadmap item: health probes, graceful shutdown, backups, restore
drills, migration rollback, and documented incident response.

The code already provides the probes and lifecycle hooks; the backup, restore,
rollback, and incident processes are **procedural/manual** and must be practised
before the v1.0 exit criteria can be met.

> **No drill has been executed or recorded in this repository.** Staged scripts
> exist under [`../../scripts/drills/`](../../scripts/drills/README.md), but a
> drill counts as evidenced only when an operator runs it against a disposable
> stack and commits the YAML record from
> [`evidence/README.md`](evidence/README.md). Documentation and scripts are not
> evidence of a pass.

## Index

| Document | Purpose |
|---|---|
| [README.md](README.md) | This status overview (you are here). |
| [backup-and-restore.md](backup-and-restore.md) | PostgreSQL logical/named-volume backups, restore drills, verification queries. |
| [migration-rollback.md](migration-rollback.md) | Alembic `upgrade head` / `downgrade -1` procedure and expected data loss. |
| [../../scripts/drills/README.md](../../scripts/drills/README.md) | Staged backup/restore and rollback drill scripts, safety contract and environment inputs. |
| [evidence/README.md](evidence/README.md) | Manual-record convention for drill evidence; currently no records. |
| [../runbooks/incident-response.md](../runbooks/incident-response.md) | Symptom triage, correlation, mitigation, escalation, and follow-up. |

## Current status

Legend: **In code** = implemented by the running application; **Procedure** =
documented manual steps; **Gap** = not yet implemented or not yet evidenced.

| Capability | Status | Where / evidence |
|---|---|---|
| Liveness probe `/api/v1/health/live` | In code | `backend/health.py` returns `{"status": "ok"}` (always `200`, no dependency checks). The Compose `backend` healthcheck calls it. |
| Readiness `/api/v1/health` and `/api/v1/health/ready` | In code | `backend/health.py` probes PostgreSQL with `SELECT 1` and RAG state via `rag.is_ready()`; `200` only when both pass, otherwise `503`. Failure details are logged server-side only. |
| Request correlation | In code | `backend/main.py` adds the `X-Request-ID` header to every response and logs `[request_id=...]`; startup, shutdown, and listener events use `[correlation_id=...]`. |
| Graceful shutdown | In code | FastAPI lifespan in `backend/main.py`: stops the notification listener, disposes the SQLAlchemy engine, then clears RAG state. Each step is attempted even if an earlier one fails. |
| Database persistence | In code | `docker-compose.yml` stores PostgreSQL files in the named volume `postgres_data` and Ollama models in `ollama_data`. `docker compose down -v` deletes both. |
| Schema migrations | In code + procedure | Alembic config in `alembic.ini` / `migrations/`; the URL is injected from env-based settings, never stored in config. Apply with `alembic upgrade head`; see [migration-rollback.md](migration-rollback.md). |
| Scheduled/automated backups | Gap | No scheduler or backup job exists in the repo; run [backup-and-restore.md](backup-and-restore.md) manually and keep artifacts off-host. |
| Restore drill evidence | Gap — script staged, no record | `scripts/drills/backup_restore.sh` / `.ps1` can stage the exercise; no record exists in [evidence/](evidence/README.md). A human must run it on a disposable stack and commit the YAML record. |
| Migration rollback | Procedure; drill staged, no record | `alembic downgrade -1` is available in code; the safe sequence is documented. `scripts/drills/migration_rollback.sh` / `.ps1` exercises the real `0004 → 0003 → base → head` chain; no record exists in [evidence/](evidence/README.md). |
| FAISS index recovery | Procedure (derived artifact) | The index lives in `FAISS_INDEX_DIR` (`faiss_index` by default) and is rebuilt from `hotel_bookings` by `rag.update_insights()` at startup and on listener events. It is not a source of truth and is not backed up. |
| Incident response | Procedure | The runbook covers 5xx, readiness `503`, DB, Ollama/model, FAISS, and import failures. |
| SLO dashboards / alerting | Gap | The roadmap target is 99.9% monthly availability with latency budgets; dashboards and alert rules belong to the separate Observability item. |

## Quick reference

- Health: `curl -i http://localhost:8000/api/v1/health/live` and
  `curl -i http://localhost:8000/api/v1/health`.
- Backup: see [backup-and-restore.md](backup-and-restore.md) — never test a
  restore against production.
- Rollback: `alembic current`, then `alembic downgrade -1`, then
  `alembic upgrade head` (back up first).
- Staged drills (never on production): set `DRILL_TARGET_PROJECT` to a
  disposable Compose project and `DRILL_CONFIRM_DESTRUCTIVE=CONFIRM-DRILL`, then
  run the chosen script in [`../../scripts/drills/`](../../scripts/drills/README.md).
  Records land in [`evidence/`](evidence/README.md); a script exiting `0` means
  it completed, not that the drill passed.
- Incident: capture the `X-Request-ID` response header and grep it in
  `docker compose logs backend` before changing anything.

## Scope notes

These procedures assume the Compose stack in `docker-compose.yml` (services
`db`, `backend`, `frontend`, optional `ollama`) and the environment variables in
`.env.example`. Passwords are read from the environment or a secret manager; no
real credential values belong in these documents, commands, shell history, or
logs.
