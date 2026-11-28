#!/usr/bin/env bash
# Shared safety and evidence helpers for the U2.2 staged drills.
# SOURCE this file from a drill script; never execute it directly.
#
# Design rules:
#   * No drill may target a protected or shared Compose project unless the
#     operator explicitly sets DRILL_ALLOW_NON_DISPOSABLE_TARGET=1.
#   * Destructive steps need an explicit typed confirmation (interactive) or
#     DRILL_CONFIRM_DESTRUCTIVE=CONFIRM-DRILL (non-interactive / CI).
#   * Credentials are never read, printed, or written to evidence: SQL commands
#     run inside the database container and expand POSTGRES_* there.
#   * Evidence records observations and the exact commands used. It never
#     asserts that a drill "passed" or that an SLO was met.

set -uo pipefail

DRILL_COMPOSE_PROJECT=""
DRILL_EVIDENCE_FILE=""
DRILL_CONFIRMATIONS=()
DRILL_TMP_DIR=""

drill_stamp() { date -u +%Y%m%dT%H%M%SZ; }

drill_die() {
    echo "REFUSED: $*" >&2
    exit 3
}

# Sanitise a value for use inside a double-quoted YAML scalar or a file name.
drill_yaml_q() {
    local v="${1//$'\n'/ }"
    v="${v//$'\r'/ }"
    v="${v//\\/\\\\}"
    v="${v//\"/\'}"
    printf '%s' "$v"
}

drill_sanitize() {
    printf '%s' "$1" | tr -cs '[:alnum:]' '_' | tr '[:upper:]' '[:lower:]' | sed 's/^_//; s/_$//'
}

# Require an explicit, disposable-looking Compose project name.
drill_guard_target() {
    local p="${DRILL_TARGET_PROJECT:-}"
    [[ -n "$p" ]] || drill_die "DRILL_TARGET_PROJECT must name a disposable Compose project"
    local lower="${p,,}"
    case "$lower" in
        hotel-rag|hotel_rag|production|prod|live|staging|stage|main|default|docker-compose)
            drill_die "protected target '$p' is never a drill target"
            ;;
    esac
    if [[ "$lower" == *prod* || "$lower" == *live* ]]; then
        drill_die "target '$p' looks non-disposable (prod/live); refused"
    fi
    if [[ "$lower" =~ ^hotel-(drill|capacity|chaos)([-_][a-z0-9_-]+)?$ ]]; then
        :
    elif [[ "${DRILL_ALLOW_NON_DISPOSABLE_TARGET:-0}" == "1" ]]; then
        echo "WARNING: '$p' is outside the disposable allowlist; explicitly overridden by DRILL_ALLOW_NON_DISPOSABLE_TARGET=1" >&2
    else
        drill_die "target '$p' is not a recognised disposable project; set DRILL_ALLOW_NON_DISPOSABLE_TARGET=1 only if you own the target"
    fi
    DRILL_COMPOSE_PROJECT="$p"
    if ! drill_confirm_action "run a staged drill against project '$p'"; then
        drill_die "confirmation not given for target '$p'"
    fi
}

# Every destructive step calls this immediately before acting.
drill_confirm_action() {
    local description="$1"
    if [[ "${DRILL_CONFIRM_DESTRUCTIVE:-}" == "CONFIRM-DRILL" ]]; then
        DRILL_CONFIRMATIONS+=("env-authorized: $description")
        return 0
    fi
    if [[ -t 0 ]]; then
        local answer
        read -r -p "CONFIRM: $description -- type CONFIRM-DRILL: " answer
        if [[ "$answer" == "CONFIRM-DRILL" ]]; then
            DRILL_CONFIRMATIONS+=("interactive: $description")
            return 0
        fi
    fi
    echo "REFUSED: confirmation required for: $description" >&2
    return 1
}

drill_compose() { docker compose -p "$DRILL_COMPOSE_PROJECT" "$@"; }

# Run psql inside the db container. User/db are expanded by the container shell;
# no password or host connection string ever reaches our process or the log.
drill_psql() {
    local db="$1" sql="$2"
    if [[ "$db" == "DEFAULT" ]]; then
        drill_compose exec -T db sh -c 'psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"' drill-psql "$sql"
    else
        drill_compose exec -T db sh -c 'psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$1" -c "$2"' drill-psql "$db" "$sql"
    fi
}

# Minimal read-only HTTP probe run INSIDE the disposable backend container.
# It prints only status, error code, request_id and (optionally) readiness
# dependencies -- never response bodies with data or credentials.
DRILL_PROBE_SNIPPET='
import json, sys, urllib.request, urllib.error

def summary(raw, show_deps):
    try:
        d = json.loads(raw)
        parts = ["code=" + str(d.get("code", "")), "request_id=" + str(d.get("request_id", ""))]
        if show_deps and isinstance(d, dict) and "dependencies" in d:
            parts.append("dependencies=" + json.dumps(d["dependencies"], sort_keys=True))
        return " ".join(parts)
    except Exception:
        return "non-json-body"

url = "http://localhost:8000/api/v1" + sys.argv[1]
method = sys.argv[2]
req = urllib.request.Request(
    url,
    data=(b"{}" if method == "POST" else None),
    method=method,
    headers={"Content-Type": "application/json"},
)
try:
    with urllib.request.urlopen(req, timeout=8) as r:
        print(r.status, summary(r.read(4096).decode("utf-8", "replace"), len(sys.argv) > 3))
except urllib.error.HTTPError as e:
    print(e.code, summary(e.read(4096).decode("utf-8", "replace"), len(sys.argv) > 3))
except Exception as e:
    print("TRANSPORT_ERROR", type(e).__name__)
'

drill_probe() {
    local path="$1" method="${2:-GET}" deps="${3:-}"
    local args=("$path" "$method")
    [[ -n "$deps" ]] && args+=("deps")
    drill_compose exec -T backend python -c "$DRILL_PROBE_SNIPPET" "${args[@]}"
}

drill_wait_db() {
    local timeout="${DRILL_DB_WAIT_SECONDS:-90}" elapsed=0
    while (( elapsed < timeout )); do
        if drill_compose exec -T db sh -c 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB" -q' >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
        elapsed=$((elapsed + 2))
    done
    return 1
}

# Create a unique evidence file and write its YAML header.
drill_init_evidence() {
    local family="$1" drill_name
    drill_name="$(drill_sanitize "$2")"
    [[ -n "$drill_name" ]] || drill_die "invalid drill name: $2"
    local root
    case "$family" in
        resilience) root="${DRILL_REPO_ROOT}/docs/resilience/evidence" ;;
        capacity)   root="${DRILL_REPO_ROOT}/docs/capacity/evidence" ;;
        *) drill_die "unknown evidence family: $family" ;;
    esac
    mkdir -p "$root"
    local file="${root}/$(drill_stamp)-${drill_name}-$(drill_sanitize "$DRILL_COMPOSE_PROJECT").yaml"
    [[ -e "$file" ]] && drill_die "evidence file already exists: $file"
    DRILL_EVIDENCE_FILE="$file"
    {
        printf 'schema_version: 1\n'
        printf 'record_type: staged_drill_evidence\n'
        printf 'drill: %s\n' "$drill_name"
        printf 'recorded_at_utc: "%s"\n' "$(drill_stamp)"
        printf 'operator: "%s"\n' "$(drill_yaml_q "${DRILL_OPERATOR:-unspecified-operator}")"
        printf 'target_compose_project: "%s"\n' "$(drill_yaml_q "$DRILL_COMPOSE_PROJECT")"
        printf 'target_assessment: disposable-allowlist-or-explicit-override\n'
        printf 'review_status: awaiting_human_review\n'
        printf 'slo_status: PROPOSED_NOT_APPROVED\n'
        printf 'credentials_logged: false\n'
        printf 'notes: "%s"\n' "$(drill_yaml_q "${DRILL_NOTES:-}")"
        printf 'steps:\n'
    } > "$DRILL_EVIDENCE_FILE"
}

# Record a command and its real output; never fabricate or pre-fill results.
drill_record_command() {
    local name="$1"; shift
    local display="$*"
    # "--as '<literal command>'" records the exact command instead of the
    # helper-function invocation (used for psql / alembic / pg_dump wrappers).
    if [[ "${1:-}" == "--as" ]]; then
        display="$2"
        shift 2
    fi
    {
        printf '  - step: %s\n' "$name"
        printf '    command: >-\n'
        printf '%s\n' "$display" | sed 's/^/      /'
        printf '    output: |\n'
    } >> "$DRILL_EVIDENCE_FILE"
    local out rc
    if out=$("$@" 2>&1); then rc=0; else rc=$?; fi
    if [[ -n "$out" ]]; then
        printf '%s\n' "$out" | sed 's/^/      /' >> "$DRILL_EVIDENCE_FILE"
    else
        printf '      (no output)\n' >> "$DRILL_EVIDENCE_FILE"
    fi
    printf '    exit_code: %s\n' "$rc" >> "$DRILL_EVIDENCE_FILE"
    return "$rc"
}

# Record an observation that was captured into a variable (one probe call).
drill_record_observation() {
    local name="$1" command="$2" output="$3"
    {
        printf '  - step: %s\n' "$name"
        printf '    command: >-\n'
        printf '%s\n' "$command" | sed 's/^/      /'
        printf '    output: |\n'
        printf '%s\n' "$output" | sed 's/^/      /'
    } >> "$DRILL_EVIDENCE_FILE"
}

# Record an expected/observed assertion. Caller decides the final status.
drill_assert() {
    local name="$1" expected="$2" observed="$3"
    local result="differ"
    [[ "$expected" == "$observed" ]] && result="matched"
    {
        printf '  - assertion: %s\n' "$name"
        if [[ "$expected" == *$'\n'* ]]; then
            printf '    expected: |-\n'
            printf '%s\n' "$expected" | sed 's/^/      /'
        else
            printf '    expected: "%s"\n' "$(drill_yaml_q "$expected")"
        fi
        if [[ "$observed" == *$'\n'* ]]; then
            printf '    observed: |-\n'
            printf '%s\n' "$observed" | sed 's/^/      /'
        else
            printf '    observed: "%s"\n' "$(drill_yaml_q "$observed")"
        fi
        printf '    result: %s\n' "$result"
    } >> "$DRILL_EVIDENCE_FILE"
    [[ "$result" == "matched" ]]
}

drill_make_tmp() {
    DRILL_TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/hotel-drill.XXXXXX")"
    printf '%s\n' "$DRILL_TMP_DIR"
}

drill_cleanup_tmp() {
    if [[ -n "$DRILL_TMP_DIR" && -d "$DRILL_TMP_DIR" && "${DRILL_KEEP_ARTIFACTS:-0}" != "1" ]]; then
        rm -rf "$DRILL_TMP_DIR"
    fi
}
trap drill_cleanup_tmp EXIT

# Teardown is opt-in: leaving a disposable stack up for inspection is the default.
drill_maybe_teardown() {
    if [[ "${DRILL_TEARDOWN:-0}" == "1" ]]; then
        if drill_confirm_action "delete disposable project '$DRILL_COMPOSE_PROJECT' and its named volumes"; then
            drill_record_command "teardown_disposable_project" drill_compose down -v || true
        fi
    fi
}

drill_finalize() {
    local status="$1" checks="$2"
    {
        printf 'confirmations:\n'
        if [[ ${#DRILL_CONFIRMATIONS[@]} -eq 0 ]]; then
            printf '  - none\n'
        else
            for c in "${DRILL_CONFIRMATIONS[@]}"; do
                printf '  - "%s"\n' "$(drill_yaml_q "$c")"
            done
        fi
        printf 'final_status: %s\n' "$status"
        printf 'verification_checks: %s\n' "$checks"
        printf 'review_note: "Recorded observations only. No drill pass/fail or SLO approval is asserted; a human must review and commit this record."\n'
    } >> "$DRILL_EVIDENCE_FILE"
    printf 'Evidence written to: %s\n' "$DRILL_EVIDENCE_FILE"
}
