# Resilience drill evidence (manual records)

This directory holds **operator-recorded** output from the staged U2.2 backup,
restore and migration-rollback drills. It is **not** a set of test fixtures and
it is **not** proof that any drill has already been executed.

- **No drill has been run or recorded in this repository.** A file exists here
  only when a human/operator has run a drill and chosen to commit its record.
- Records are YAML files named
  `<UTC timestamp>-<drill>-<compose-project>.yaml`, written by
  `scripts/drills/backup_restore.*` and
  `scripts/drills/migration_rollback.*`.
- Each record contains the target Compose project, confirmation trail, the
  commands used, observed output, expected/observed assertions and a
  `review_status: awaiting_human_review`. A clean run records observations;
  it does **not** certify a pass, an SLO, or a decision.
- Credentials are never written to these files. Verification SQL runs inside
  the disposable database container and uses container-side environment names.
- Dumps, logs and other artifacts stay in a temporary directory and are not
  committed. Only the small YAML record is intended for version control.
- Reviewer checklist before committing: confirm the target was a disposable
  project (or an explicitly documented override), confirm no secret or guest
  data appears in the record, confirm the timestamp and operator are correct,
  and confirm the assertions reflect actual observed output.

Related scripts and procedures: [`../../scripts/drills/README.md`](../../scripts/drills/README.md),
[`../backup-and-restore.md`](../backup-and-restore.md) and
[`../migration-rollback.md`](../migration-rollback.md).
