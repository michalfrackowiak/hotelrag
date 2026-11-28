#!/usr/bin/env bash
# U2.2 staged drill: alembic upgrade head -> insert row -> downgrade -1 ->
# downgrade base -> upgrade head, with schema assertions at each step.
# Matches the real 0001 -> 0002 -> 0003 -> 0004 chain (head = 0004).
#
# Destructive steps (downgrade -1, downgrade base) are confirmed immediately
# before they run. Everything happens in a disposable Compose project.
# Exit codes: 0 = script completed (NOT a certification), 1 = mismatch/error,
# 3 = refused by the safety guard.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DRILL_REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$DRILL_REPO_ROOT"
source "$SCRIPT_DIR/common.sh"

if [[ "${1:-}" == "--help" ]]; then
    sed -n '2,9p' "${BASH_SOURCE[0]}"
    echo
    echo 'Usage: DRILL_TARGET_PROJECT=hotel-drill DRILL_CONFIRM_DESTRUCTIVE=CONFIRM-DRILL bash scripts/drills/migration_rollback.sh'
    exit 0
fi
[[ -f .env ]] || drill_die "expected .env at repository root; see .env.example"

drill_guard_target
PROJECT="$DRILL_COMPOSE_PROJECT"
STAMP="$(drill_stamp)"
FIXTURE="DRILL_ROLLBACK_${STAMP}"
drill_init_evidence resilience migration_rollback
EVIDENCE="$DRILL_EVIDENCE_FILE"
printf 'Evidence: %s\n' "$EVIDENCE"

abort() { drill_finalize "aborted" "incomplete"; exit "${1:-1}"; }

REV_SQL='SELECT version_num FROM alembic_version;'
REV_COUNT_SQL='SELECT COUNT(*) FROM alembic_version;'
COUNT_SQL='SELECT COUNT(*) FROM hotel_bookings;'
FIXTURE_SQL="SELECT COUNT(*) FROM hotel_bookings WHERE hotel = '${FIXTURE}';"
COLUMN_SQL="SELECT column_name FROM information_schema.columns WHERE table_name = 'hotel_bookings' AND column_name IN ('tenant_id','property_id','market_segment','dataset_version') ORDER BY column_name;"
INDEX_SQL="SELECT indexname FROM pg_indexes WHERE tablename = 'hotel_bookings' AND indexname LIKE 'ix_hotel_bookings%' ORDER BY indexname;"
CONSTRAINT_SQL="SELECT conname FROM pg_constraint WHERE conrelid = 'hotel_bookings'::regclass AND contype = 'c' ORDER BY conname;"
TABLE_SQL="SELECT to_regclass('public.hotel_bookings');"

HEAD_COLUMNS='dataset_version
market_segment
property_id
tenant_id'
HEAD_INDEXES='ix_hotel_bookings_arrival_date_month
ix_hotel_bookings_arrival_date_year
ix_hotel_bookings_canceled_year
ix_hotel_bookings_country
ix_hotel_bookings_country_year
ix_hotel_bookings_hotel
ix_hotel_bookings_hotel_year_month
ix_hotel_bookings_tenant_property
ix_hotel_bookings_year_month'
PRE_0004_INDEXES='ix_hotel_bookings_arrival_date_month
ix_hotel_bookings_arrival_date_year
ix_hotel_bookings_canceled_year
ix_hotel_bookings_country
ix_hotel_bookings_country_year
ix_hotel_bookings_hotel
ix_hotel_bookings_hotel_year_month
ix_hotel_bookings_year_month'
THREE_CONSTRAINTS='ck_hotel_bookings_adr_nonnegative
ck_hotel_bookings_is_canceled
ck_hotel_bookings_stays_nonnegative'

scalar() {
    local sql="$1"
    drill_psql DEFAULT "$sql" | head -n1 | tr -d '[:space:]'
}

multi() { drill_psql DEFAULT "$1" | sed '/^$/d'; }

alembic_step() {
    local label="$1"; shift
    drill_record_command "$label" --as "docker compose -p $PROJECT run --rm backend alembic $*" drill_compose run --rm backend alembic "$@"
}

mismatches=0
assert_or_count() {
    if ! drill_assert "$1" "$2" "$3"; then mismatches=$((mismatches + 1)); fi
}

# 1. Bring up the disposable stack at head.
drill_record_command "build_backend_image" --as "docker compose -p $PROJECT build backend" drill_compose build backend || abort
drill_record_command "start_disposable_db" --as "docker compose -p $PROJECT up -d db" drill_compose up -d db || abort
drill_wait_db || abort
alembic_step "upgrade_to_head" upgrade head || abort

assert_or_count "head_revision" "0004" "$(scalar "$REV_SQL")"
assert_or_count "head_columns_0003_plus_0004" "$HEAD_COLUMNS" "$(multi "$COLUMN_SQL")"
assert_or_count "head_index_count_nine" "9" "$(multi "$INDEX_SQL" | wc -l | tr -d ' ')"
assert_or_count "head_index_set" "$HEAD_INDEXES" "$(multi "$INDEX_SQL")"
assert_or_count "head_check_constraints" "$THREE_CONSTRAINTS" "$(multi "$CONSTRAINT_SQL")"

INSERT_SQL="INSERT INTO hotel_bookings (hotel, is_canceled, lead_time, arrival_date_year, arrival_date_month, arrival_date_day_of_month, adr, stays_in_week_nights, stays_in_weekend_nights, country, revenue, market_segment, dataset_version, tenant_id, property_id) VALUES ('${FIXTURE}', 0, 10, 2026, 'January', 1, 120.00, 2, 1, 'ZZ', 360.00, 'drill', 'dev', 'default', 'default');"
drill_record_command "insert_fixture_row" --as "psql INSERT INTO hotel_bookings (synthetic marker hotel='${FIXTURE}')" drill_psql DEFAULT "$INSERT_SQL" || abort
assert_or_count "fixture_row_present_at_head" "1" "$(scalar "$FIXTURE_SQL")"

# 2. Downgrade one revision: 0004 -> 0003 (drops provisional tenant scope).
if ! drill_confirm_action "run 'alembic downgrade -1' in disposable project '$PROJECT' (drops 0004 columns/index)"; then abort; fi
alembic_step "downgrade_minus_one_0004_to_0003" downgrade -1 || abort
assert_or_count "revision_after_downgrade_minus_one" "0003" "$(scalar "$REV_SQL")"
assert_or_count "columns_after_downgrade_minus_one" 'dataset_version
market_segment' "$(multi "$COLUMN_SQL")"
assert_or_count "indexes_after_downgrade_minus_one" "$PRE_0004_INDEXES" "$(multi "$INDEX_SQL")"
assert_or_count "fixture_row_survives_one_step_downgrade" "1" "$(scalar "$FIXTURE_SQL")"

# 3. Downgrade to base: drops the table AND its data.
if ! drill_confirm_action "run 'alembic downgrade base' in disposable project '$PROJECT' (DROPS hotel_bookings and all rows)"; then abort; fi
alembic_step "downgrade_base_0003_to_0001_to_pre_migration" downgrade base || abort
assert_or_count "no_revision_at_base" "0" "$(scalar "$REV_COUNT_SQL")"
assert_or_count "table_absent_at_base" "" "$(scalar "$TABLE_SQL")"

# 4. Re-apply head and confirm the full schema comes back empty.
alembic_step "upgrade_head_again" upgrade head || abort
assert_or_count "revision_after_reupgrade" "0004" "$(scalar "$REV_SQL")"
assert_or_count "columns_after_reupgrade" "$HEAD_COLUMNS" "$(multi "$COLUMN_SQL")"
assert_or_count "indexes_after_reupgrade" "$HEAD_INDEXES" "$(multi "$INDEX_SQL")"
assert_or_count "constraints_after_reupgrade" "$THREE_CONSTRAINTS" "$(multi "$CONSTRAINT_SQL")"
assert_or_count "table_empty_after_reupgrade" "0" "$(scalar "$COUNT_SQL")"

drill_record_command "reinsert_fixture_after_reupgrade" --as "psql INSERT INTO hotel_bookings (synthetic marker hotel='${FIXTURE}')" drill_psql DEFAULT "$INSERT_SQL" || abort
assert_or_count "fixture_restored_after_reupgrade" "1" "$(scalar "$FIXTURE_SQL")"

drill_maybe_teardown
if (( mismatches == 0 )); then
    drill_finalize "recorded" "all_assertions_matched"
else
    drill_finalize "recorded" "${mismatches}_assertion(s)_differ"
    exit 1
fi
