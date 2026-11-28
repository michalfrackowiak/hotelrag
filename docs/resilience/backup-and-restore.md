# Backup and restore procedures

> **Warning — never test a restore against production.** Rehearse every restore
> in a disposable database or a separate Compose project. A restore overwrites
> data; an incorrect target is unrecoverable without a good backup.

> **Warning — secrets must not appear in commands, logs, shell history, or
> tickets.** The primary commands below need no password; if a password is ever
> required, read it from a secret manager or a protected `.env` into the
> `PGPASSWORD` environment variable. Never type or paste a literal password into
> a command line: shell history records everything you type, and
> `docker compose exec -e PGPASSWORD=<value>` exposes the value in the process
> list. Redact secrets from any logs or transcripts you keep.

This procedure targets the Compose `db` service (`postgres:16`) defined in
`docker-compose.yml`. Run the commands from the repository root.

## Staged drill script (U2.2 — not yet evidenced)

[`scripts/drills/backup_restore.sh`](../../scripts/drills/backup_restore.sh)
(PowerShell: [`backup_restore.ps1`](../../scripts/drills/backup_restore.ps1))
automates a **disposable-only** version of the checklist below: it builds the
backend image, starts the named project, applies `alembic upgrade head`, inserts
two synthetic fixture rows, streams `pg_dump -Fc` to a temporary artifact,
creates a **new** database, runs `pg_restore --clean --if-exists`, then compares
revision, row count, revenue aggregate, fixture marker and the index set
against the recorded baseline. It drops only the temporary restore database
unless `DRILL_KEEP_RESTORE_DB=1`; whole-project teardown is opt-in.

```bash
export DRILL_TARGET_PROJECT=hotel-drill
export DRILL_CONFIRM_DESTRUCTIVE=CONFIRM-DRILL   # only after verifying the target
bash scripts/drills/backup_restore.sh
```

The guard refuses `hotel-rag`, `prod`/`live`-style targets and any project
outside the disposable allowlist unless `DRILL_ALLOW_NON_DISPOSABLE_TARGET=1`
is set by an owner. Each run writes
`docs/resilience/evidence/<UTC timestamp>-backup-restore-<project>.yaml`; see
[evidence/README.md](evidence/README.md). **No record has been committed, so no
restore drill has been evidenced.** The manual checklist below is still the
authoritative procedure for a full exercise, including off-host encrypted
storage and volume-level restores that the script does not perform.

## What is and is not backed up

| Asset | Source of truth | Backed up here? |
|---|---|---|
| `hotel_bookings` rows and schema | PostgreSQL named volume `postgres_data` | Yes — logical `pg_dump` and volume-level copy below. |
| Alembic revision state (`alembic_version`) | Same database | Yes — included in a logical dump. |
| FAISS index (`FAISS_INDEX_DIR`, default `faiss_index`) | Derived from `hotel_bookings` by `rag.update_insights()` | No. It is a rebuildable artifact, not a source of truth; do not restore it in place of data. |
| Ollama models (`ollama_data`) | Pulled from a model registry | No. Re-pull them with `ollama pull` if needed. |
| `.env` / secrets | Secret manager / protected local file | No. Keep them out of backup artifacts and logs. |

Booking data may contain sensitive information: encrypt backups at rest,
restrict access, and apply the project's retention policy.

## Before you begin

1. Confirm the target database identity: `DATABASE_NAME` and `DATABASE_USER` in
   `.env`. Compose injects them into the `db` container as `POSTGRES_DB` and
   `POSTGRES_USER`; the commands below expand those names inside the container,
   so no host-side variables need to be exported.
2. No password is required for the documented commands: `docker compose exec -T
   db` runs as the container's `postgres` user and connects over the local Unix
   socket. If your image requires TCP authentication, use the `/tmp/.pgpass`
   fallback below. Never type a literal password into a command or pass it with
   `-e PGPASSWORD=<value>`; both are visible in shells and process lists.
3. Use a destination outside the Compose volumes, in a location you have
   confirmed is gitignored or outside the repository, for example `backups/`.
   Never place dumps in a directory bind-mounted into the application.
4. Record the current state for later comparison: `alembic current` and the
   verification queries below.

## Logical backup with `pg_dump` (recommended)

The `db` service in `docker-compose.yml` publishes **no host port**, so a host
`pg_dump` against localhost cannot work. Run `pg_dump` inside the `db` container
instead and stream the custom-format dump (`-Fc`) to a file on the host. `-T`
keeps stdout byte-exact, and `sh -c` makes `POSTGRES_USER` / `POSTGRES_DB`
expand inside the container rather than in your shell.

```bash
mkdir -p backups
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' \
  > "backups/hotel_$(date +%Y%m%d_%H%M%S).dump"
```

PowerShell (use `cmd /c` so the redirect stays binary-safe; the backticks escape
`$` for PowerShell, and the container shell expands it):

```powershell
New-Item -ItemType Directory -Force backups | Out-Null
$stamp = Get-Date -Format yyyyMMdd_HHmmss
cmd /c "docker compose exec -T db sh -c `"pg_dump -U `$POSTGRES_USER -d `$POSTGRES_DB -Fc`" > backups\hotel_$stamp.dump"
```

An optional plain-SQL export (`-Fp`, restored with `psql`) is useful for
inspection but is larger and slower to restore; prefer `-Fc` for disaster
recovery.

### Fallback when local socket authentication is unavailable

If your PostgreSQL image requires a password over TCP, create a mode-0600
`/tmp/.pgpass` **as the `postgres` user** (a writable location, not `/root`) and
point `PGPASSFILE` at it. Keep the source file out of version control, never
print its contents, and never put the password itself in a command:

```bash
# ops/pgpass (gitignored) holds: *:5432:*:<user>:<password-from-secret-manager>
docker compose exec -T db sh -c 'umask 077 && cat > /tmp/.pgpass && chmod 600 /tmp/.pgpass' \
  < ops/pgpass
docker compose exec -T db sh -c \
  'PGPASSFILE=/tmp/.pgpass pg_dump -h localhost -p 5432 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' \
  > "backups/hotel_$(date +%Y%m%d_%H%M%S).dump"
docker compose exec -T db sh -c 'rm -f /tmp/.pgpass'
```

Do not use `docker compose run --rm db` here: it creates a second container and
can make the `db` hostname resolve to that container instead of the running
database. `docker compose exec -T db` always targets the live service.

## Named-volume backup (physical copy)

Use this for a full cluster copy, including roles and all databases. It is less
portable than `pg_dump` and requires stopping the database for a consistent
filesystem snapshot. Confirm the actual volume name first — Compose prefixes it
with the project name:

```bash
docker compose config --volumes          # e.g. postgres_data
docker volume ls                         # e.g. hotel-rag_postgres_data
```

Backup:

```bash
docker compose stop db                  # clean shutdown => consistent files
docker run --rm \
  -v hotel-rag_postgres_data:/volume \
  -v "$PWD/backups:/backup" \
  alpine tar czf "/backup/postgres_data_$(date +%Y%m%d_%H%M%S).tar.gz" -C /volume .
docker compose start db
```

Restore a volume copy **only in a disposable drill project**. Create a separate
Compose project with its own named volume and use that volume name in the
`docker run` mount; confirm it with `docker volume ls` first. Never restore a
volume copy into the live stack, and never use the default project here.

```bash
docker compose -p hotel-drill up -d db        # creates hotel-drill_postgres_data
docker compose -p hotel-drill stop db         # clean shutdown of the DRILL database
docker run --rm \
  -v hotel-drill_postgres_data:/volume \
  -v "$PWD/backups:/backup" \
  alpine sh -c 'find /volume -mindepth 1 -delete && tar xzf /backup/postgres_data_<timestamp>.tar.gz -C /volume'
docker compose -p hotel-drill start db
```

Replace `<timestamp>` with the artifact name. `find ... -delete` is
destructive: verify the project and volume names twice. This command must never
target the live `postgres_data` volume or the default Compose project, and the
database must be stopped (not accepting writes) before the copy.

## Restore drill checklist

Run this at least once before v1.0 and record the result; **no such record
exists in this repository yet**. Use a **separate Compose project name**
(`-p hotel-drill`) so the drill gets its own named volume and cannot touch
production data. Use the same `.env`, but carry `-p hotel-drill` on every
`docker compose` command below. The staged script described above covers the
logical-dump subset; the remaining checklist items (off-host encrypted copies,
volume-level copy, smoke checks, named sign-off) stay manual.

- [ ] Start and wait for the disposable stack:

  ```bash
  docker compose -p hotel-drill up -d db
  docker compose -p hotel-drill ps        # wait until db is healthy
  ```

- [ ] Backups exist, are non-zero in size, and are stored off-host and encrypted.
- [ ] The dump is readable:

  ```bash
  docker compose -p hotel-drill exec -T db sh -c 'pg_restore -l' \
    < "backups/hotel_<timestamp>.dump"
  ```

  Its listing includes `hotel_bookings`, its indexes, and `alembic_version`.
- [ ] Baseline captured from the source before the backup: `alembic current`,
      `SELECT COUNT(*)`, and the aggregate queries below.
- [ ] Writers stopped on the source stack (no `POST /api/v1/generate-data`, no
      seed import); the drill stack has no writers.
- [ ] Restore streamed into the drill database:

  ```bash
  docker compose -p hotel-drill exec -T db \
    sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner' \
    < "backups/hotel_<timestamp>.dump"
  ```

- [ ] `SELECT version_num FROM alembic_version;` in the restored target reports
      `0004` (the current head; `0004` adds only provisional tenant-scope columns
      and an index, D3).
- [ ] Row counts and aggregate results match the baseline (queries below, run
      with `docker compose -p hotel-drill ...`).
- [ ] If RAG is exercised, the FAISS index is rebuilt from restored data, not
      copied from an old index directory.
- [ ] Smoke checks pass: with the drill stack's `RAG_ENABLED=false`, start
      `backend` and `frontend`, then check `GET /api/v1/health/live`,
      `GET /api/v1/health`, `POST /api/v1/analytics`, and optionally
      `POST /api/v1/ask`.
- [ ] Timestamps, commands (secrets redacted), results, and named sign-off are
      recorded as the disaster-recovery exercise evidence.
- [ ] Drill resources are removed with `docker compose -p hotel-drill down -v`
      (safe only because this is the drill project); artifacts are not reused as
      live data.

## Verification queries

Run inside the container (no host port or password needed). Pass the query as an
environment value so quotes inside it survive the shell:

```bash
docker compose exec -T -e SQL="<SQL>" db \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$SQL"'
```

Use `docker compose -p hotel-drill ...` when verifying the drill target.

| Purpose | SQL |
|---|---|
| Migration revision | `SELECT version_num FROM alembic_version;` |
| Row count | `SELECT COUNT(*) AS bookings FROM hotel_bookings;` |
| Date coverage | `SELECT MIN(arrival_date_year) AS first_year, MAX(arrival_date_year) AS last_year FROM hotel_bookings;` |
| Hotel distribution | `SELECT hotel, COUNT(*) AS bookings FROM hotel_bookings GROUP BY hotel ORDER BY hotel;` |
| Revenue total | `SELECT ROUND(SUM(revenue), 2) AS total_revenue FROM hotel_bookings;` |
| Index presence | `SELECT indexname FROM pg_indexes WHERE tablename = 'hotel_bookings' ORDER BY indexname;` |

Expected indexes after a healthy `alembic upgrade head` (five from `0001`,
three from `0002`, one from `0004`):
`ix_hotel_bookings_arrival_date_year`, `ix_hotel_bookings_arrival_date_month`,
`ix_hotel_bookings_hotel`, `ix_hotel_bookings_country`,
`ix_hotel_bookings_year_month`, `ix_hotel_bookings_hotel_year_month`,
`ix_hotel_bookings_country_year`, `ix_hotel_bookings_canceled_year`,
`ix_hotel_bookings_tenant_property`.

## Emergency restore onto the live stack (last resort)

Prefer restoring into a fresh cluster or volume and switching traffic. If an
in-place restore is unavoidable:

1. Stop writers first: `docker compose stop backend frontend`. A restore must not
   race with `POST /api/v1/generate-data` or an import.
2. Stream the drill-verified backup into the live `db` container (no host port
   or password needed):

   ```bash
   docker compose exec -T db \
     sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner' \
     < "backups/hotel_<timestamp>.dump"
   ```
3. Run every verification query and `alembic current`; confirm the frontend
   analytics numbers match a known-good report.
4. Restart with `docker compose start backend frontend` and watch
   `GET /api/v1/health` until it returns `200`.
5. Record the incident in the
   [incident response runbook](../runbooks/incident-response.md).

Never use `docker compose down -v` as a "fix": it deletes `postgres_data` and
`ollama_data` permanently.

## Scheduling and retention (currently manual)

There is no automated backup job in the repository. Until one is added and
tested, run the logical backup on a schedule you control (for example, daily),
keep at least 30 days of off-host encrypted copies, and perform a restore drill
after any schema migration, before each release, and at least quarterly.
