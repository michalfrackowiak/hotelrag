#!/usr/bin/env bash
# U2.2 staged drill: inject dependency faults in a DISPOSABLE Compose stack.
# Scenarios: DB outage (always), Ollama outage and corrupt FAISS index copy
# (only with DRILL_RAG=1 and the ollama profile). Expected degradation and
# recovery are recorded as observations; no SLO is asserted.
#
# Exit codes: 0 = script completed (NOT a certification), 1 = observed
# mismatch/error, 3 = refused by the safety guard.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DRILL_REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$DRILL_REPO_ROOT"
source "$SCRIPT_DIR/common.sh"

if [[ "${1:-}" == "--help" ]]; then
    sed -n '2,8p' "${BASH_SOURCE[0]}"
    echo
    echo 'Usage: DRILL_TARGET_PROJECT=hotel-capacity DRILL_RAG=0 DRILL_CONFIRM_DESTRUCTIVE=CONFIRM-DRILL bash scripts/drills/failure_injection.sh'
    exit 0
fi
[[ -f .env ]] || drill_die "expected .env at repository root; see .env.example"

drill_guard_target
PROJECT="$DRILL_COMPOSE_PROJECT"
RAG="${DRILL_RAG:-0}"
drill_init_evidence capacity failure_injection
EVIDENCE="$DRILL_EVIDENCE_FILE"
printf 'Evidence: %s\n' "$EVIDENCE"

mismatches=0
abort() { drill_finalize "aborted" "incomplete"; exit "${1:-1}"; }
assert_or_count() {
    if ! drill_assert "$1" "$2" "$3"; then mismatches=$((mismatches + 1)); fi
}
first_token() { printf '%s\n' "$1" | awk 'NR==1 {print $1}'; }
has_text() { printf '%s\n' "$1" | grep -q "$2" && printf 'present' || printf 'missing'; }

probe_and_record() {
    local name="$1" path="$2" method="${3:-GET}" deps="${4:-}"
    local out
    out="$(drill_probe "$path" "$method" "$deps" 2>&1 || true)"
    drill_record_observation "$name" "probe $method /api/v1${path} in disposable backend (deps=${deps:-no})" "$out"
    printf '%s\n' "$out"
}

wait_live() {
    local timeout="${DRILL_BACKEND_WAIT_SECONDS:-120}" elapsed=0 out
    while (( elapsed < timeout )); do
        out="$(drill_probe /health/live GET 2>/dev/null || true)"
        [[ "$(first_token "$out")" == "200" ]] && return 0
        sleep 3
        elapsed=$((elapsed + 3))
    done
    return 1
}

# 1. Disposable stack (RAG profile only when explicitly requested).
UP_CMD=(up -d --build db backend)
if [[ "$RAG" == "1" ]]; then UP_CMD=(--profile ollama up -d --build db backend ollama); fi
drill_record_command "start_disposable_stack" --as "docker compose -p $PROJECT ${UP_CMD[*]}" drill_compose "${UP_CMD[@]}" || abort
drill_wait_db || abort
wait_live || { echo "backend liveness never became 200" >&2; abort; }

RAG_MODE="$(drill_compose exec -T backend sh -c 'printf "%s\n" "${RAG_ENABLED:-unset}"' 2>/dev/null | head -n1 | tr -d '[:space:]')"
printf '  rag_profile_requested: "%s"\n  rag_enabled_in_container: "%s"\n' "$RAG" "$RAG_MODE" >> "$EVIDENCE"

base_live="$(probe_and_record "baseline_liveness" /health/live GET)"
base_ready="$(probe_and_record "baseline_readiness" /health/ready GET deps)"
base_analytics="$(probe_and_record "baseline_analytics" /analytics POST)"
assert_or_count "baseline_liveness_200" "200" "$(first_token "$base_live")"
# Analytics-only mode (DRILL_RAG != 1) has no ready RAG chain by design, so
# readiness is 503 with healthy dependencies; RAG mode expects 200.
expected_ready="503"
[[ "$RAG" == "1" ]] && expected_ready="200"
assert_or_count "baseline_readiness_expected" "$expected_ready" "$(first_token "$base_ready")"
assert_or_count "baseline_database_dependency_available" "absent" "$(has_text "$base_ready" 'not available')"

# 2. Database outage: liveness stays up, readiness degrades, business request errors.
if ! drill_confirm_action "stop the db service in disposable project '$PROJECT' (database outage exercise)"; then abort; fi
drill_record_command "stop_db_fault" --as "docker compose -p $PROJECT stop db" drill_compose stop db || abort
sleep 3
outage_live="$(probe_and_record "db_outage_liveness" /health/live GET)"
outage_ready="$(probe_and_record "db_outage_readiness" /health/ready GET deps)"
outage_analytics="$(probe_and_record "db_outage_analytics" /analytics POST)"
assert_or_count "db_outage_liveness_still_200" "200" "$(first_token "$outage_live")"
assert_or_count "db_outage_readiness_is_503" "503" "$(first_token "$outage_ready")"
assert_or_count "db_outage_database_dependency_degraded" "present" "$(has_text "$outage_ready" 'not available')"
analytics_status="$(first_token "$outage_analytics")"
if [[ "$analytics_status" =~ ^[45][0-9][0-9]$ ]]; then
    assert_or_count "db_outage_analytics_has_request_id" "present" "$(has_text "$outage_analytics" 'request_id=')"
else
    assert_or_count "db_outage_analytics_is_an_error" "4xx/5xx" "$analytics_status"
fi

if drill_confirm_action "restart the db service in disposable project '$PROJECT' (DB recovery)"; then
    drill_record_command "recover_db" --as "docker compose -p $PROJECT start db" drill_compose start db || abort
    drill_wait_db || abort
    rec_ready="$(probe_and_record "db_recovery_readiness" /health/ready GET deps)"
    rec_analytics="$(probe_and_record "db_recovery_analytics" /analytics POST)"
    assert_or_count "db_recovery_readiness_expected" "$expected_ready" "$(first_token "$rec_ready")"
    assert_or_count "db_recovery_database_dependency_available" "absent" "$(has_text "$rec_ready" 'not available')"
    assert_or_count "db_recovery_analytics_200" "200" "$(first_token "$rec_analytics")"
else
    abort
fi

# 3/4. Model and index faults require the RAG profile; otherwise record not run.
if [[ "$RAG" != "1" ]]; then
    printf '  - step: ollama_and_index_faults\n    result: not_run\n    reason: "DRILL_RAG is not 1; ollama profile disabled (see FAILURE_INJECTION.md)"\n' >> "$EVIDENCE"
else
    if ! drill_confirm_action "stop ollama in disposable project '$PROJECT' (model outage exercise)"; then abort; fi
    drill_record_command "stop_ollama_fault" --as "docker compose -p $PROJECT --profile ollama stop ollama" drill_compose --profile ollama stop ollama || abort
    sleep 2
    ollama_ready="$(probe_and_record "ollama_outage_readiness" /health/ready GET deps)"
    ollama_ask="$(probe_and_record "ollama_outage_ask" /ask POST)"
    analytics_during_ollama="$(probe_and_record "ollama_outage_analytics" /analytics POST)"
    assert_or_count "ollama_outage_analytics_still_200" "200" "$(first_token "$analytics_during_ollama")"
    printf '  ollama_outage_expected: "readiness reports vector_store/qa_chain not initialized and /ask is unavailable; compare with observed fields above"\n' >> "$EVIDENCE"

    if drill_confirm_action "start ollama and recreate backend in disposable project '$PROJECT' (model recovery)"; then
        drill_record_command "recover_ollama" --as "docker compose -p $PROJECT --profile ollama start ollama" drill_compose --profile ollama start ollama || abort
        drill_record_command "recreate_backend_after_ollama" --as "docker compose -p $PROJECT up -d --force-recreate backend" drill_compose up -d --force-recreate backend || abort
        wait_live || abort
        rec_ollama_ready="$(probe_and_record "ollama_recovery_readiness" /health/ready GET deps)"
        assert_or_count "ollama_recovery_readiness_200" "200" "$(first_token "$rec_ollama_ready")"
    else
        abort
    fi

    CORRUPT_CMD='mkdir -p "${FAISS_INDEX_DIR:-faiss_index}" && [ -f "${FAISS_INDEX_DIR:-faiss_index}/index.faiss" ] && cp "${FAISS_INDEX_DIR:-faiss_index}/index.faiss" "${FAISS_INDEX_DIR:-faiss_index}/index.faiss.drill-backup" || true; printf "CORRUPT-DRILL" > "${FAISS_INDEX_DIR:-faiss_index}/index.faiss"'
    if ! drill_confirm_action "write invalid bytes into a COPY of the FAISS index in disposable project '$PROJECT' (original moved aside)"; then abort; fi
    drill_record_command "corrupt_index_copy" --as "docker compose -p $PROJECT exec -T backend sh -c '<write invalid bytes to index.faiss; original kept as .drill-backup>'" drill_compose exec -T backend sh -c "$CORRUPT_CMD" || abort
    drill_record_command "recreate_backend_with_rebuild_mode" --as "docker compose -p $PROJECT up -d --force-recreate -e RAG_INDEX_RECOVERY_MODE=rebuild backend" drill_compose up -d --force-recreate -e RAG_INDEX_RECOVERY_MODE=rebuild backend || abort
    wait_live || abort
    idx_ready="$(probe_and_record "corrupt_index_rebuild_readiness" /health/ready GET deps)"
    assert_or_count "corrupt_index_rebuild_readiness_200" "200" "$(first_token "$idx_ready")"
    printf '  corrupt_index_expected: "with RAG_INDEX_RECOVERY_MODE=rebuild the index is rebuilt from DB data; in fail mode readiness 503 is expected (not an incident)"\n' >> "$EVIDENCE"
fi

drill_maybe_teardown
if (( mismatches == 0 )); then
    drill_finalize "recorded" "all_assertions_matched"
else
    drill_finalize "recorded" "${mismatches}_assertion(s)_differ"
    exit 1
fi
