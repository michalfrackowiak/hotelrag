# Incident response runbook

Scope: the Compose stack in `docker-compose.yml` (`db`, `backend`, `frontend`,
optional `ollama`) and the API under `/api/v1` (`API_PREFIX`). Use this alongside
[resilience/README.md](../resilience/README.md),
[backup-and-restore.md](../resilience/backup-and-restore.md), and
[migration-rollback.md](../resilience/migration-rollback.md).

Ground rules: preserve evidence before changing state; never put real
credentials, full connection strings, or customer data into tickets or logs;
prefer a disposable environment for experiments.

## Symptoms and first probes

| Symptom | Likely cause | First probe |
|---|---|---|
| **API 5xx** (unified body with `detail`, `code`, `request_id`) | Unhandled exception, dependency failure, bad deploy | `X-Request-ID` from the failing response, then `docker compose logs --tail=200 backend` filtered on that id |
| **readiness 503** on `GET /api/v1/health` or `/api/v1/health/ready` | Database unavailable or RAG not initialized | Read the `dependencies` object (`database`, `vector_store`, `qa_chain`), then check `db` / `ollama` |
| **liveness fails** on `GET /api/v1/health/live` | Process down, crash loop, port conflict | `docker compose ps`, `docker compose logs --tail=200 backend` |
| **DB outage** | Container stopped, volume issue, connection timeout (`DATABASE_CONNECT_TIMEOUT_SECONDS`), bad configuration | `docker compose ps db`, `pg_isready`, `SELECT 1` |
| **Ollama/model outage** | `ollama` profile not running, models not pulled, wrong `OLLAMA_BASE_URL` | `curl http://localhost:11434/api/tags`, `docker compose --profile ollama ps` |
| **corrupt/stale FAISS index** | Old index under `FAISS_INDEX_DIR`, failed rebuild, data changed without rebuild | Compare answer citations with database aggregates; inspect rebuild logs |
| **failed import** | Invalid CSV rows, constraint violations, wrong path | `python seed.py --dry-run` summary (`rows_skipped`), seed logs |
| Slow or timed-out UI calls | `FRONTEND_CONNECT_TIMEOUT_SECONDS` / `FRONTEND_READ_TIMEOUT_SECONDS`, expensive analytics or model calls | Response timing, `POST /api/v1/analytics`, model latency |

Note: in analytics-only mode (`RAG_ENABLED=false`), readiness `503` with
`vector_store: "not initialized"` and `POST /api/v1/ask` returning `503` are
**expected degraded behavior**, not an incident by themselves. Startup with
`RAG_ENABLED=true` fails loudly if Ollama or the database is unavailable.

## Triage order

1. **Declare and scope.** Start an incident note: start time, reporter,
   affected endpoints/users, and the last change (deploy, migration, import,
   model pull). Decide whether production data is at risk; if so, stop writes
   (`docker compose stop backend frontend`) before mitigation.
2. **Separate process from dependency.** Call liveness, then readiness:

   ```bash
   curl -i http://localhost:8000/api/v1/health/live   # process only, always 200 when up
   curl -i http://localhost:8000/api/v1/health        # 200 ready / 503 not ready
   ```

   Liveness down means a restart/crash-loop path. Liveness up but readiness
   `503` means a dependency path.
3. **Capture correlation ids.** Every response carries `X-Request-ID`; the
   error body repeats it as `request_id`, and logs contain `[request_id=...]`.
   Capture it before continuing:

   ```bash
   curl -sS -D - -o /dev/null http://localhost:8000/api/v1/health | grep -i x-request-id
   docker compose logs backend | grep -F '<request-id-from-header>'
   ```

   PowerShell: `docker compose logs backend | Select-String '<request-id-from-header>'`.
   Startup, shutdown, and listener events use `[correlation_id=...]` instead;
   use those ids to trace initialization or background insight rebuilds.
4. **Check stack health and logs:**

   ```bash
   docker compose ps
   docker compose logs --tail=200 backend
   docker compose logs --tail=200 db
   docker compose logs --tail=200 ollama   # if the profile is enabled
   ```
5. **Identify the failing dependency** from the readiness `dependencies`
   values, then apply the matching mitigation below.
6. **Mitigate, then verify** liveness/readiness and one representative business
   request (`POST /api/v1/analytics`; `POST /api/v1/ask` when RAG is enabled).
7. **Monitor** for recurrence (5xx rate, readiness status, latency) before
   closing. Record end time and impact for the SLO (target: 99.9% monthly
   availability).

## Mitigation by symptom

### API 5xx

- Use the `X-Request-ID` to pull the server-side exception from
  `[request_id=...]` logs; clients receive only the safe generic body.
- If one request class fails, reproduce with the same payload and rule out
  validation (`422`), payload limit (`413`, `code: "payload_too_large"`), and
  unsupported paths (`404`) — these are not 5xx.
- If systemic after a deploy or migration, roll back the last change: see
  [migration-rollback.md](../resilience/migration-rollback.md) for
  `alembic current` / `alembic downgrade -1`, then restart `backend`. Restore
  data only from a verified backup.
- Escalate with the request id and a redacted log excerpt; do not paste secrets.

### Readiness 503

- `database: "not available"` — go to the DB outage steps.
- `vector_store: "not initialized"` / `qa_chain: "not initialized"` — check the
  Ollama/model and FAISS steps. In `RAG_ENABLED=false` mode this is expected.
- Readiness probes log full failures server-side only; use those log lines for
  root cause.

### DB outage

```bash
docker compose ps db
docker compose exec -T db pg_isready -U "$DATABASE_USER" -d "$DATABASE_NAME"
docker compose exec -T db psql -U "$DATABASE_USER" -d "$DATABASE_NAME" -c 'SELECT 1;'
```

- Restart the service with `docker compose restart db` (Compose uses the
  `postgres_data` named volume; `restart: unless-stopped` is already set).
- If startup/config is wrong, verify the `DATABASE_*` values in `.env` and that
  the backend resolves `DATABASE_HOST=db` inside Compose.
- If data corruption is suspected: stop writers, then restore into a
  **disposable** target using
  [backup-and-restore.md](../resilience/backup-and-restore.md). Never restore
  over live data as the first action, and never run `docker compose down -v`.

### Ollama/model outage

```bash
docker compose --profile ollama ps
curl -sS http://localhost:11434/api/tags
docker compose --profile ollama exec ollama ollama pull nomic-embed-text:latest
docker compose --profile ollama exec ollama ollama pull phi4:latest
```

- Confirm `RAG_ENABLED=true` only when the `ollama` profile is running; the
  backend reads `OLLAMA_BASE_URL` (`http://ollama:11434` inside Compose),
  `OLLAMA_EMBEDDING_MODEL`, and `OLLAMA_LLM_MODEL`.
- If models are missing, pull them into `ollama_data` (persisted) and restart
  the backend so `update_insights()` runs at startup.
- To restore analytics service quickly, set `RAG_ENABLED=false`, restart the
  backend, and communicate that `POST /api/v1/ask` is unavailable (`503`) while
  readiness reports RAG as not ready. Re-enable only after a successful rebuild.

### Corrupt or stale FAISS index

- The index under `FAISS_INDEX_DIR` (default `faiss_index`) is derived from
  `hotel_bookings`; it is not backed up and is not a source of truth.
- Stop writes, move the suspect index directory aside (do not delete it), then
  rebuild from data: restart the backend with `RAG_ENABLED=true` so
  `rag.update_insights()` recreates the index, or trigger the same function
  explicitly from a backend shell.
- If the rebuild fails, fix the Ollama/embedding dependency first; startup in
  RAG mode must fail loudly rather than serve stale answers.
- Verify by asking a known question and comparing `citations[].supporting_values`
  with the database aggregates from the verification queries.

### Failed import

- Re-run validation with `python seed.py --dry-run`; inspect `rows_skipped` and
  the CSV file name in the log summary (no connection details are logged).
- Check the CSV path, required columns (`hotel`, `is_canceled`), and constraints
  (`is_canceled` in 0/1, non-negative `adr` and stays).
- `--truncate` deletes and reinserts in one transaction, so a failed run leaves
  the table unchanged; append mode can duplicate rows. If bad rows were
  committed, roll back using a verified backup rather than manual SQL.
- Never import production data into a test database, or test data into
  production.

## Escalation

Escalate to the service owner / primary on-call when: readiness stays `503`
after the first mitigation, data loss or corruption is suspected, a downgrade
fails mid-way, more than one dependency is degraded, or the incident threatens
the 99.9% availability target. Include:

- start time, affected endpoints, and user impact;
- the `X-Request-ID` values and redacted `[request_id=...]` /
  `[correlation_id=...]` log excerpts;
- `docker compose ps`, the readiness payload, last known good `alembic current`,
  and the last deploy, migration, or import;
- mitigation already attempted and its result.

For security-sensitive or data-protection concerns, follow the project's
security reporting path and avoid copying personal data into the ticket.

## Post-incident follow-up

1. Write a blameless timeline: detection, triage, mitigation, recovery, and
   total user-visible downtime (for the SLO record).
2. Identify the root cause and contributing factors (missing alert, slow
   rebuild, wrong configuration, untested backup, etc.).
3. Add or update a regression test or document so the same symptom has a known
   probe; add monitoring/alert coverage under the Observability workstream.
4. If recovery used a backup or rollback, schedule and record the next restore
   drill, and update
   [backup-and-restore.md](../resilience/backup-and-restore.md).
5. Record action items with owners and dates; revisit the roadmap and any
   relevant ADR if the incident changed architecture (storage, models, jobs).
6. Close the incident only after verifying health probes and a representative
   business request for at least one observation window.

## Do not

- Do not test restores or downgrades against production.
- Do not put passwords or connection strings in commands, logs, or tickets.
- Do not run `docker compose down -v` to "clean up" during an incident.
- Do not edit the schema with manual SQL; use Alembic.
- Do not delete a suspect FAISS index before moving it aside for inspection.
