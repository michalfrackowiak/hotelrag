# Migration rollback procedure

Alembic is the only supported schema path for this project (`alembic.ini`,
`migrations/versions/`). The connection URL is built from the `DATABASE_*`
environment settings at runtime; it is never stored in `alembic.ini` or in a
migration file.

> **Precondition: take a backup first.** A downgrade is not a restore. Follow
> [backup-and-restore.md](backup-and-restore.md) and keep a verified `pg_dump`
> before touching revisions. Never practise rollback against production data.

## Current migrations

The head revision is **`0004`** (`0004_tenant_scope.py`). The chain is:

- `0001_create_hotel_bookings.py` — creates `hotel_bookings` with five indexes
  (`ix_hotel_bookings_arrival_date_year`, `ix_hotel_bookings_arrival_date_month`,
  `ix_hotel_bookings_hotel`, `ix_hotel_bookings_country`,
  `ix_hotel_bookings_year_month`) and three named CHECK constraints.
- `0002_performance_indexes.py` — adds three composite indexes
  (`ix_hotel_bookings_hotel_year_month`, `ix_hotel_bookings_country_year`,
  `ix_hotel_bookings_canceled_year`).
- `0003_global_filter_columns.py` — adds nullable `market_segment` and
  `dataset_version` columns.
- `0004_tenant_scope.py` — adds nullable `tenant_id`/`property_id` columns and
  `ix_hotel_bookings_tenant_property`. This is **provisional schema preparation
  only** (D3): the columns are inert and must never be used as an authorization
  scope.

At head the table has **nine `ix_hotel_bookings*` indexes** (5 + 3 + 1), plus
the primary-key index `hotel_bookings_pkey` which is not a migration artifact.
Downgrades run one revision at a time; read the target migration's
`downgrade()` before running it.

## Staged drill script (U2.2 — not yet evidenced)

[`scripts/drills/migration_rollback.sh`](../../scripts/drills/migration_rollback.sh)
(PowerShell: [`migration_rollback.ps1`](../../scripts/drills/migration_rollback.ps1))
practises the chain above in a disposable Compose project: `alembic upgrade
head` → assert revision `0004`, the nine named indexes, the two 0003 filter
columns, the two 0004 tenant columns and three CHECK constraints → insert one
synthetic row → `alembic downgrade -1` → assert revision `0003`, tenant columns
and index gone, row still present → `alembic downgrade base` → assert no
revision and no table → `alembic upgrade head` → assert the full schema is back
and empty, then re-insert the synthetic row. Both downgrades are separately
confirmed immediately before they run.

```bash
export DRILL_TARGET_PROJECT=hotel-drill
export DRILL_CONFIRM_DESTRUCTIVE=CONFIRM-DRILL   # only after verifying the target
bash scripts/drills/migration_rollback.sh
```

The guard refuses protected/non-disposable targets unless an owner sets
`DRILL_ALLOW_NON_DISPOSABLE_TARGET=1`. Each run writes
`docs/resilience/evidence/<UTC timestamp>-migration-rollback-<project>.yaml`;
see [evidence/README.md](evidence/README.md). **No record has been committed,
so no rollback drill has been evidenced.** The manual steps below remain the
authoritative procedure for a real rollback (backup first, freeze writes,
validate derived artifacts).

## Step-by-step rollback

1. **Freeze writes.** Stop the API and frontend, or otherwise ensure no
   `POST /api/v1/generate-data` calls, seed imports, or listener rebuilds can
   write while the schema changes:

   ```bash
   docker compose stop backend frontend
   ```

2. **Back up the database** as described in
   [backup-and-restore.md](backup-and-restore.md). Record the backup file name
   and timestamp in the change log.

3. **Inspect the current revision** from the repository root:

   ```bash
   docker compose run --rm backend alembic current   # expected: 0004 (head)
   docker compose run --rm backend alembic history   # optional: show upgrade path
   ```

   A local install can use `alembic current` / `alembic history` directly.

4. **Downgrade one revision:**

   ```bash
   docker compose run --rm backend alembic downgrade -1
   ```

   `-1` means *one revision*, not revision number 1. To target a specific
   revision use `alembic downgrade <revision>`; read that migration's
   `downgrade()` body first, because future migrations may be destructive or
   irreversible.

5. **Verify the downgrade:**

   ```bash
   docker compose run --rm backend alembic current   # expected: 0003 (one below head)
   docker compose exec -T db psql -U "$DATABASE_USER" -d "$DATABASE_NAME" -c '\dt'
   ```

   The `tenant_id`/`property_id` columns and `ix_hotel_bookings_tenant_property`
   should be gone; `alembic_version` should report `0003`. Reaching the empty
   pre-migration state requires downgrading through `0003`, `0002` and `0001`
   (`alembic downgrade base`), not a single `-1`.

6. **Re-apply the schema:**

   ```bash
   docker compose run --rm backend alembic upgrade head
   docker compose run --rm backend alembic current   # expected: 0004 (head)
   docker compose exec -T db psql -U "$DATABASE_USER" -d "$DATABASE_NAME" -c '\d hotel_bookings'
   ```

   Confirm the table, its nine indexes (0001 + 0002 + 0004), the two filter
   columns added by 0003, and the three `ck_hotel_bookings_*` constraints exist.

7. **Re-import data if required.** A one-revision downgrade/upgrade preserves
   rows; a full `downgrade base` drops the table and its data. After a full
   downgrade, `upgrade head` creates an empty table. Validate first, then import:

   ```bash
   docker compose run --rm backend python seed.py --dry-run
   docker compose run --rm backend python seed.py
   ```

   Do **not** pass `--truncate` on an already populated table unless you intend
   to delete every row: the delete and batched inserts share one transaction, so
   a failed import leaves the table unchanged, but a successful one replaces all
   data. Append mode does not deduplicate.

8. **Rebuild derived artifacts.** With `RAG_ENABLED=true`, restarting the
   backend runs `rag.update_insights()` at startup and recreates the FAISS index
   from the restored/re-imported database. If the on-disk index is stale, move
   `FAISS_INDEX_DIR` aside rather than deleting it, then rebuild:

   ```bash
   docker compose start backend frontend
   curl -i http://localhost:8000/api/v1/health
   ```

9. **Verify readiness** returns `200` with `database: connected` and
   `vector_store` / `qa_chain` `initialized` when RAG is enabled (in
   analytics-only mode, RAG not ready is expected). Re-run the verification
   queries from backup-and-restore.md and compare with the pre-rollback
   baseline.

## Expected data loss

- `0004` down removes the provisional tenant columns and their index (no data
  scope is enforced — D3); `0003` down removes `market_segment` and
  `dataset_version`; `0002` down removes the three composite indexes.
- The final `0001` downgrade drops the `hotel_bookings` table: **all bookings**
  are lost, including CSV imports and rows created by `POST /api/v1/generate-data`.
- The five 0001 indexes and the named CHECK constraints are removed with the
  table; the `alembic_version` row for `0001` is removed and the schema is back
  to its pre-migration state.
- The FAISS index is not touched by Alembic. It survives on disk but is stale
  relative to the restored data; rebuild it from the database.
- There is no automatic undo. Rows can only come back from a backup or a CSV
  re-import; anything not captured there is gone.

## If a downgrade fails mid-way

1. Stop writes and re-check `alembic current`; a partially applied migration can
   leave the revision and the physical schema out of sync.
2. Do not hand-edit tables to "fix" the revision — manual SQL is not a supported
   schema path.
3. Restore the backed-up database into a disposable target and verify it, then
   re-run the rollback there. Escalate if the production target is already
   partially changed; follow the incident runbook.
