# U2.2 staged drill scripts

Shell (`.sh`, for Linux/macOS/Git Bash) and PowerShell (`.ps1`, for Windows)
versions of the same four drills. They are **manual evidence tools**, not CI
gates and not proof of any completed exercise. **No drill has been executed in
this repository.** A result exists only when an operator runs a script and
commits the YAML record it writes.

| Drill | Shell | PowerShell | Evidence destination |
|---|---|---|---|
| PostgreSQL dump → new DB → restore → checks | `backup_restore.sh` | `backup_restore.ps1` | `docs/resilience/evidence/` |
| Alembic upgrade → insert → `downgrade -1`/`base` → schema checks | `migration_rollback.sh` | `migration_rollback.ps1` | `docs/resilience/evidence/` |
| DB outage (+ optional Ollama / index corruption) | `failure_injection.sh` | `failure_injection.ps1` | `docs/capacity/evidence/` |
| Capacity/load runner skeleton (no fabricated results) | `capacity_runner.sh` | `capacity_runner.ps1` | `docs/capacity/evidence/` |

`common.sh` / `common.ps1` are helpers only; do not run them directly.

## Safety contract (all scripts)

1. `DRILL_TARGET_PROJECT` is mandatory. Only names matching
   `hotel-drill*`, `hotel-capacity*` or `hotel-chaos*` are accepted. Protected
   names (`hotel-rag`, `prod`, `production`, `live`, `staging`, ...) and any
   name containing `prod`/`live` are refused outright. Another name requires the
   explicit escape hatch `DRILL_ALLOW_NON_DISPOSABLE_TARGET=1` — use it only if
   you own the target.
2. Every destructive step prompts for the typed phrase `CONFIRM-DRILL`.
   Non-interactive runs (CI) must set
   `DRILL_CONFIRM_DESTRUCTIVE=CONFIRM-DRILL` after manually validating the
   target. The confirmation trail is written into the evidence file.
3. No password, connection string, raw response body or guest data is read or
   logged. SQL and `pg_dump`/`pg_restore` run inside the disposable database
   container and expand `POSTGRES_*` there. HTTP probes print only status,
   error code, `request_id` and readiness dependencies.
4. Only synthetic fixture rows are inserted. The backup drill creates and then
   drops a temporary database in the disposable cluster; the index fault copies
   the index before overwriting the copy. Teardown of the whole Compose
   project is **opt-in** (`DRILL_TEARDOWN=1`) and separately confirmed.
5. Each run writes a new timestamped YAML file. Re-running is safe: it does not
   overwrite earlier evidence and leaves the source database untouched.
6. Evidence records observations and can report differing assertions. Exit code
   `0` means the script ran to completion — **not** that a drill passed; `1`
   means a mismatch or runtime error; `3` means the safety guard refused.

## Environment inputs

| Variable | Meaning |
|---|---|
| `DRILL_TARGET_PROJECT` | Required disposable Compose project name. |
| `DRILL_CONFIRM_DESTRUCTIVE` | `CONFIRM-DRILL` for non-interactive authorisation. |
| `DRILL_ALLOW_NON_DISPOSABLE_TARGET` | `1` only with explicit ownership of a non-standard target. |
| `DRILL_OPERATOR` / `DRILL_NOTES` | Recorded in evidence; never include secrets. |
| `DRILL_TEARDOWN` | `1` to delete the disposable project and volumes after the run. |
| `DRILL_KEEP_ARTIFACTS` / `DRILL_KEEP_RESTORE_DB` | `1` to retain temp dumps / restore DB for inspection. |
| `DRILL_RAG` | `1` to include the Ollama and index scenarios (slow, needs models). |
| `DRILL_SAMPLES_FILE` / `DRILL_SAMPLES_FORMAT` | Real raw load-generator output. CSV is supported by both scripts; `jsonl` is supported by the PowerShell runner only (the bash runner is CSV-only and records `aborted` for JSONL). |
| `DRILL_SCENARIO`, `DRILL_DATASET_TIER`, `DRILL_CONCURRENCY_TIER`, `DRILL_PROFILE`, `DRILL_TOOL_VERSION`, `DRILL_CONFIG_SNAPSHOT`, `DRILL_WINDOW_START`, `DRILL_WINDOW_END` | Context fields for capacity records; missing values are recorded as `not_recorded` / `null`, never guessed. |

## Examples (safe, disposable)

```bash
export DRILL_TARGET_PROJECT=hotel-drill
export DRILL_CONFIRM_DESTRUCTIVE=CONFIRM-DRILL   # only after checking the target
bash scripts/drills/backup_restore.sh
bash scripts/drills/migration_rollback.sh
export DRILL_TARGET_PROJECT=hotel-capacity
bash scripts/drills/failure_injection.sh          # analytics-only by default
bash scripts/drills/capacity_runner.sh            # not_run record, no numbers invented
```

```powershell
$env:DRILL_TARGET_PROJECT = 'hotel-drill'
$env:DRILL_CONFIRM_DESTRUCTIVE = 'CONFIRM-DRILL'
.\scripts\drills\backup_restore.ps1
.\scripts\drills\migration_rollback.ps1
$env:DRILL_TARGET_PROJECT = 'hotel-capacity'
.\scripts\drills\failure_injection.ps1
.\scripts\drills\capacity_runner.ps1
```

The drills expect a `.env` at the repository root with a non-placeholder
`DATABASE_PASSWORD` (see `.env.example`) and a working Docker Compose setup.
The GitHub Actions wrapper is `.github/workflows/drills.yml`: manual dispatch
only, evidence artifact upload, and no pass/fail gate.

## What this does not do

- It does not mark any roadmap item complete, approve a D4 number, or turn a
  PROPOSED threshold into an SLO.
- It does not replace the human restore/rollback/fault checklists in
  `docs/resilience/` and `docs/capacity/`.
- It does not exercise production, a shared environment, or a real customer
  dataset, and it does not commit evidence on your behalf.
