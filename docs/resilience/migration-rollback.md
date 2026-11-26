# Migration rollback procedure

Alembic is the only supported schema path for this project (`alembic.ini`,
`migrations/versions/`). The connection URL is built from the `DATABASE_*`
environment settings at runtime; it is never stored in `alembic.ini` or in a
migration file.

> **Precondition: take a backup first.** A downgrade is not a restore. Follow
> [backup-and-restore.md](backup-and-restore.md) and keep a verified `pg_dump`
> before touching revisions. Never practise rollback against production data.

## Current migration

The only revision today is `0001` (`0001_create_hotel_bookings.py`). Its
`upgrade()` creates `hotel_bookings`, five indexes, and three named CHECK
constraints; its `downgrade()` drops the indexes and then drops the table.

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
   docker compose run --rm backend alembic current   # expected: 0001 (head)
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
   docker compose run --rm backend alembic current   # expected: no revision applied
   docker compose exec -T db psql -U "$DATABASE_USER" -d "$DATABASE_NAME" -c '\dt'
   ```

   `hotel_bookings` and its indexes should be gone; `alembic_version` should
   have no `0001` row.

6. **Re-apply the schema:**

   ```bash
   docker compose run --rm backend alembic upgrade head
   docker compose run --rm backend alembic current   # expected: 0001 (head)
   docker compose exec -T db psql -U "$DATABASE_USER" -d "$DATABASE_NAME" -c '\d hotel_bookings'
   ```

   Confirm the table, its five indexes, and the three `ck_hotel_bookings_*`
   constraints exist.

7. **Re-import data if required.** A fresh `upgrade head` creates an empty
   table; the downgrade did not preserve rows. Validate first, then import:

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

- The `0001` downgrade drops the `hotel_bookings` table: **all bookings** are
  lost, including CSV imports and rows created by `POST /api/v1/generate-data`.
- The five indexes and the named CHECK constraints are removed with the table.
- The `alembic_version` row for `0001` is removed; the schema is back to its
  pre-migration state.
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
