#!/usr/bin/env bash
# U2.2 staged drill: PostgreSQL pg_dump -> new database -> pg_restore -> checks.
#
# Safe by construction:
#   * refuses any target that is not a disposable Compose project;
#   * needs an explicit confirmation for the restore (--clean) and the drop;
#   * writes only synthetic fixture rows and drops the temporary restore DB;
#   * never reads or prints a password.
#
# Exit codes: 0 = script completed (NOT a certification), 1 = observed mismatch
# or runtime error, 3 = refused by the safety guard.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DRILL_REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$DRILL_REPO_ROOT"
source "$SCRIPT_DIR/common.sh"

if [[ "${1:-}" == "--help" ]]; then
    sed -n '2,12p' "${BASH_SOURCE[0]}"
    echo
    echo 'Usage: DRILL_TARGET_PROJECT=hotel-drill DRILL_CONFIRM_DESTRUCTIVE=CONFIRM-DRILL bash scripts/drills/backup_restore.sh'
    exit 0
fi

if [[ ! -f .env ]]; then
    drill_die "expected .env at repository root; copy .env.example and set a non-placeholder DATABASE_PASSWORD"
fi

drill_guard_target
PROJECT="$DRILL_COMPOSE_PROJECT"
STAMP="$(drill_stamp)"
RESTORE_DB="drill_restore_$(printf '%s' "$STAMP" | tr -cd '[:alnum:]' | tr '[:upper:]' '[:lower:]')"
FIXTURE="DRILL_FIXTURE_${STAMP}"
drill_init_evidence resilience backup_restore
EVIDENCE="$DRILL_EVIDENCE_FILE"

printf 'Evidence: %s\n' "$EVIDENCE"
printf 'Disposable project: %s ; temporary restore database: %s\n' "$PROJECT" "$RESTORE_DB"

abort() {
    drill_finalize "aborted" "incomplete"
    exit "${1:-1}"
}

dump_artifact() {
    drill_compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$DUMP_FILE"
}

restore_artifact() {
    drill_compose exec -T db sh -c 'pg_restore -U "$POSTGRES_USER" -d "$1" --clean --if-exists --no-owner' drill-restore "$RESTORE_DB" < "$DUMP_FILE"
}

dump_meta() {
    stat -c 'size_bytes=%s' "$DUMP_FILE"
    sha256sum "$DUMP_FILE" | awk '{print "sha256="$1}'
}

# 1. Disposable stack and known schema state.
drill_record_command "build_backend_image" --as "docker compose -p $PROJECT build backend" drill_compose build backend || abort
drill_record_command "start_disposable_db" --as "docker compose -p $PROJECT up -d db" drill_compose up -d db || abort
drill_wait_db || { echo "DB did not become ready" >&2; abort; }
drill_record_command "alembic_upgrade_head_source" --as "docker compose -p $PROJECT run --rm backend alembic upgrade head" drill_compose run --rm backend alembic upgrade head || abort

REVISION_SQL='SELECT version_num FROM alembic_version;'
COUNT_SQL='SELECT COUNT(*) FROM hotel_bookings;'
REVENUE_SQL='SELECT ROUND(SUM(revenue), 2) FROM hotel_bookings;'
FIXTURE_SQL="SELECT COUNT(*) FROM hotel_bookings WHERE hotel = '${FIXTURE}';"
INDEX_SQL="SELECT indexname FROM pg_indexes WHERE tablename = 'hotel_bookings' AND indexname LIKE 'ix_hotel_bookings%' ORDER BY indexname;"

source_revision="$(drill_psql DEFAULT "$REVISION_SQL" | head -n1 | tr -d '[:space:]')"
if ! drill_assert "source_revision_is_head" "0004" "$source_revision"; then abort; fi

# 2. Deterministic synthetic fixture (no production or guest data).
INSERT_SQL="INSERT INTO hotel_bookings (hotel, is_canceled, lead_time, arrival_date_year, arrival_date_month, arrival_date_day_of_month, adr, stays_in_week_nights, stays_in_weekend_nights, country, revenue, market_segment, dataset_version, tenant_id, property_id) VALUES ('${FIXTURE}', 0, 10, 2026, 'January', 1, 100.00, 2, 1, 'ZZ', 300.00, 'drill', 'dev', 'default', 'default'), ('${FIXTURE}', 1, 20, 2026, 'February', 2, 150.00, 3, 1, 'ZZ', 600.00, 'drill', 'dev', 'default', 'default');"
drill_record_command "insert_synthetic_fixture" --as "psql INSERT INTO hotel_bookings (synthetic fixture, marker hotel='${FIXTURE}')" drill_psql DEFAULT "$INSERT_SQL" || abort

base_count="$(drill_psql DEFAULT "$COUNT_SQL" | head -n1 | tr -d '[:space:]')"
base_revenue="$(drill_psql DEFAULT "$REVENUE_SQL" | head -n1 | tr -d '[:space:]')"
base_fixture="$(drill_psql DEFAULT "$FIXTURE_SQL" | head -n1 | tr -d '[:space:]')"
base_indexes="$(drill_psql DEFAULT "$INDEX_SQL")"
if [[ "$base_fixture" != "2" ]]; then echo "fixture rows were not inserted" >&2; abort; fi

# 3. Logical dump (custom format) into a temporary host-side artifact.
drill_make_tmp >/dev/null
DUMP_FILE="${DRILL_TMP_DIR}/hotel_${STAMP}.dump"
drill_record_command "pg_dump_custom_format" --as "docker compose -p $PROJECT exec -T db sh -c 'pg_dump -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -Fc' > <tmp>/hotel_${STAMP}.dump" dump_artifact || abort
drill_record_command "dump_artifact_metadata" --as "stat + sha256sum (no credentials)" dump_meta || abort

# 4. Restore into a NEW database in the same disposable cluster.
if ! drill_confirm_action "create database '$RESTORE_DB' and run pg_restore --clean into it (disposable project '$PROJECT')"; then abort; fi
drill_record_command "create_restore_database" --as "psql -c 'CREATE DATABASE ${RESTORE_DB};' (disposable cluster)" drill_psql DEFAULT "CREATE DATABASE ${RESTORE_DB};" || abort
drill_record_command "pg_restore_into_new_database" --as "docker compose -p $PROJECT exec -T db sh -c 'pg_restore -U \"\$POSTGRES_USER\" -d $RESTORE_DB --clean --if-exists --no-owner' < <dump>" restore_artifact || abort

# 5. Verify the restored database against the recorded baseline.
restored_revision="$(drill_psql "$RESTORE_DB" "$REVISION_SQL" | head -n1 | tr -d '[:space:]')"
restored_count="$(drill_psql "$RESTORE_DB" "$COUNT_SQL" | head -n1 | tr -d '[:space:]')"
restored_revenue="$(drill_psql "$RESTORE_DB" "$REVENUE_SQL" | head -n1 | tr -d '[:space:]')"
restored_fixture="$(drill_psql "$RESTORE_DB" "$FIXTURE_SQL" | head -n1 | tr -d '[:space:]')"
restored_indexes="$(drill_psql "$RESTORE_DB" "$INDEX_SQL")"

mismatches=0
drill_assert "restored_revision_is_head" "0004" "$restored_revision" || mismatches=$((mismatches + 1))
drill_assert "restored_row_count_matches_baseline" "$base_count" "$restored_count" || mismatches=$((mismatches + 1))
drill_assert "restored_revenue_matches_baseline" "$base_revenue" "$restored_revenue" || mismatches=$((mismatches + 1))
drill_assert "restored_fixture_rows_match_baseline" "$base_fixture" "$restored_fixture" || mismatches=$((mismatches + 1))
drill_assert "restored_index_set_matches_baseline" "$base_indexes" "$restored_indexes" || mismatches=$((mismatches + 1))
drill_record_command "restored_index_list" --as "psql SELECT indexname FROM pg_indexes ... (restored database)" drill_psql "$RESTORE_DB" "$INDEX_SQL" || true

# 6. Remove only the temporary database we created, unless explicitly kept.
if [[ "${DRILL_KEEP_RESTORE_DB:-0}" == "1" ]]; then
    printf '  temporary_restore_database: kept by DRILL_KEEP_RESTORE_DB=1\n' >> "$EVIDENCE"
else
    if drill_confirm_action "drop temporary restore database '$RESTORE_DB' (disposable cluster)"; then
        drill_record_command "drop_temporary_restore_database" --as "psql -c 'DROP DATABASE ${RESTORE_DB};'" drill_psql DEFAULT "DROP DATABASE ${RESTORE_DB};" || mismatches=$((mismatches + 1))
    fi
fi

drill_maybe_teardown
if (( mismatches == 0 )); then
    drill_finalize "recorded" "all_assertions_matched"
else
    drill_finalize "recorded" "${mismatches}_assertion(s)_differ"
    exit 1
fi
