#!/usr/bin/env bash
# U2.2 capacity/load scenario runner SKELETON.
#
# This script NEVER generates, estimates or invents samples. It either:
#   (a) with no DRILL_SAMPLES_FILE: writes an explicit not_run evidence record
#       with null percentiles and exits 0, or
#   (b) with a real raw sample file from an external load generator: computes
#       p50/p95/p99, error rates and the observation window from those rows.
#
# Raw CSV header (case-sensitive): timestamp_utc,latency_ms,status[,endpoint]
#   timestamp_utc is optional; ISO-8601 UTC preferred. latency_ms >= 0.
# Percentile method: nearest-rank on sorted raw samples (no interpolation).
# All targets in docs/capacity remain PROPOSED and unapproved.
#
# Exit codes: 0 = script completed / not_run, 1 = invalid samples or error,
# 3 = refused by the safety guard.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DRILL_REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$DRILL_REPO_ROOT"
source "$SCRIPT_DIR/common.sh"

if [[ "${1:-}" == "--help" ]]; then
    sed -n '2,17p' "${BASH_SOURCE[0]}"
    echo
    echo 'Usage (skeleton, no results): DRILL_TARGET_PROJECT=hotel-capacity bash scripts/drills/capacity_runner.sh'
    echo 'Usage (with real samples):    DRILL_SAMPLES_FILE=/path/raw.csv DRILL_SCENARIO=S2 DRILL_TARGET_PROJECT=hotel-capacity bash scripts/drills/capacity_runner.sh'
    exit 0
fi

drill_guard_target
PROJECT="$DRILL_COMPOSE_PROJECT"
SAMPLES="${DRILL_SAMPLES_FILE:-}"
SCENARIO="${DRILL_SCENARIO:-skeleton}"
drill_init_evidence capacity "capacity-${SCENARIO}"
EVIDENCE="$DRILL_EVIDENCE_FILE"
printf 'Evidence: %s\n' "$EVIDENCE"

write_context() {
    printf 'scenario: "%s"\n' "$(drill_yaml_q "$SCENARIO")" >> "$EVIDENCE"
    printf 'dataset_tier: "%s"\n' "$(drill_yaml_q "${DRILL_DATASET_TIER:-not_recorded}")" >> "$EVIDENCE"
    printf 'concurrency_tier: "%s"\n' "$(drill_yaml_q "${DRILL_CONCURRENCY_TIER:-not_recorded}")" >> "$EVIDENCE"
    printf 'compose_profile: "%s"\n' "$(drill_yaml_q "${DRILL_PROFILE:-not_recorded}")" >> "$EVIDENCE"
    printf 'load_tool_version: "%s"\n' "$(drill_yaml_q "${DRILL_TOOL_VERSION:-not_recorded}")" >> "$EVIDENCE"
    printf 'config_snapshot_ref: "%s"\n' "$(drill_yaml_q "${DRILL_CONFIG_SNAPSHOT:-not_recorded}")" >> "$EVIDENCE"
    printf 'slo_status: PROPOSED_NOT_APPROVED\n' >> "$EVIDENCE"
}

if [[ -z "$SAMPLES" ]]; then
    printf '  - step: raw_samples\n    result: not_run\n    reason: "no DRILL_SAMPLES_FILE supplied; no values fabricated"\n' >> "$EVIDENCE"
    printf 'sample_count: 0\nobservation_window:\n  start: null\n  end: null\n  source: none\npercentiles_ms:\n  method: nearest_rank_on_sorted_raw_samples\n  p50: null\n  p95: null\n  p99: null\nerror_rates:\n  status_5xx: null\n  status_429: null\n  all_non_2xx: null\n' >> "$EVIDENCE"
    write_context
    drill_finalize "not_run" "no_measurements"
    exit 0
fi

if [[ ! -r "$SAMPLES" || ! -s "$SAMPLES" ]]; then
    printf '  - step: raw_samples\n    result: aborted\n    reason: "DRILL_SAMPLES_FILE is unreadable or empty"\n' >> "$EVIDENCE"
    write_context
    drill_finalize "aborted" "invalid_sample_file"
    echo "DRILL_SAMPLES_FILE is unreadable or empty: $SAMPLES" >&2
    exit 1
fi

drill_make_tmp >/dev/null
TMPDIR_DRILL="$DRILL_TMP_DIR"
LAT="$TMPDIR_DRILL/latencies.txt"
STATUS="$TMPDIR_DRILL/statuses.txt"
TS="$TMPDIR_DRILL/timestamps.txt"
SORTED="$TMPDIR_DRILL/latencies.sorted"

# Parse only real rows; reject malformed numeric fields instead of guessing.
if ! awk -F, -v lf="$LAT" -v sf="$STATUS" -v tf="$TS" '
    BEGIN { bad = 0; rows = 0 }
    NR == 1 {
        for (i = 1; i <= NF; i++) { gsub(/\r/, "", $i); h[$i] = i }
        if (!("latency_ms" in h) || !("status" in h)) exit 2
        next
    }
    NF == 0 { next }
    {
        lat = $h["latency_ms"]; st = $h["status"]
        if (lat !~ /^[0-9]+([.][0-9]+)?$/ || st !~ /^[0-9]+$/) { bad++; next }
        print lat > lf; print st > sf; rows++
        if ("timestamp_utc" in h) { ts = $h["timestamp_utc"]; gsub(/\r/, "", ts); print ts > tf }
    }
    END { if (bad > 0) exit 3; if (rows == 0) exit 4 }
' "$SAMPLES"; then
    printf '  - step: raw_samples\n    result: aborted\n    reason: "sample file malformed (missing required columns or non-numeric latency/status)"\n' >> "$EVIDENCE"
    write_context
    drill_finalize "aborted" "invalid_sample_rows"
    echo "Sample file failed validation: $SAMPLES" >&2
    exit 1
fi

total="$(wc -l < "$STATUS" | tr -d '[:space:]')"
sort -n "$LAT" > "$SORTED"
percentile() {
    local q="$1" n="$2"
    awk -v q="$q" -v n="$n" '
        NR == 1 { i = int(q * n); if (i < 1) i = 1 }
        NR == i { printf "%.3f\n", $1; exit }
    ' "$SORTED"
}
rate() {
    local count="$1" n="$2"
    awk -v c="$count" -v n="$n" 'BEGIN { if (n > 0) printf "%.6f", c / n; else printf "null" }'
}
p50="$(percentile 0.50 "$total")"
p95="$(percentile 0.95 "$total")"
p99="$(percentile 0.99 "$total")"
c5xx="$(awk '$1 >= 500 && $1 < 600 {n++} END {print n+0}' "$STATUS")"
c429="$(awk '$1 == 429 {n++} END {print n+0}' "$STATUS")"
cnon2xx="$(awk '$1 < 200 || $1 >= 300 {n++} END {print n+0}' "$STATUS")"

if [[ -s "$TS" ]]; then
    ts_min="$(sort "$TS" | head -n1)"
    ts_max="$(sort "$TS" | tail -n1)"
    window_source="derived_from_raw_sample_timestamps"
else
    ts_min="${DRILL_WINDOW_START:-null}"
    ts_max="${DRILL_WINDOW_END:-null}"
    window_source="operator_provided_or_missing"
fi

printf '  - step: raw_samples\n    result: computed_from_external_samples\n    source_file: "%s"\n    rows: %s\n' "$(drill_yaml_q "$SAMPLES")" "$total" >> "$EVIDENCE"
printf '  - step: interpretation\n    note: "Numbers above are observations from the supplied raw rows only. PROPOSED thresholds are not approved and no SLO is met or missed."\n' >> "$EVIDENCE"
printf 'sample_count: %s\n' "$total" >> "$EVIDENCE"
printf 'observation_window:\n  start: "%s"\n  end: "%s"\n  source: "%s"\n' "$(drill_yaml_q "$ts_min")" "$(drill_yaml_q "$ts_max")" "$window_source" >> "$EVIDENCE"
printf 'percentiles_ms:\n  method: nearest_rank_on_sorted_raw_samples\n  p50: %s\n  p95: %s\n  p99: %s\n' "$p50" "$p95" "$p99" >> "$EVIDENCE"
printf 'error_rates:\n  status_5xx: %s\n  status_429: %s\n  all_non_2xx: %s\n  counts:\n    status_5xx: %s\n    status_429: %s\n    all_non_2xx: %s\n' "$(rate "$c5xx" "$total")" "$(rate "$c429" "$total")" "$(rate "$cnon2xx" "$total")" "$c5xx" "$c429" "$cnon2xx" >> "$EVIDENCE"
write_context
drill_finalize "recorded" "computed_from_raw_samples_no_approval"
