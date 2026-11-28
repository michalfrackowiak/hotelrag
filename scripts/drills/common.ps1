# Shared safety and evidence helpers for the U2.2 staged drills (PowerShell).
# DOT-SOURCE this file from a drill script; never execute it directly.
#
# Same contract as common.sh: disposable target only (unless explicitly
# overridden), typed confirmation before destructive steps, no credentials in
# commands/logs/evidence, and observations only -- never a pass/fail or SLO claim.

$ErrorActionPreference = 'Stop'

$script:DrillRepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$script:DrillProject = ''
$script:DrillEvidenceFile = ''
$script:DrillConfirmations = New-Object 'System.Collections.Generic.List[string]'
$script:DrillTmpDir = ''

function Get-DrillStamp { (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ') }

function Get-DrillEnv {
    param([string]$Name, [string]$Default = '')
    $v = [Environment]::GetEnvironmentVariable($Name)
    if ([string]::IsNullOrEmpty($v)) { return $Default }
    return $v
}

function Stop-DrillRefused {
    param([Parameter(Mandatory = $true)][string]$Message)
    throw "REFUSED: $Message"
}

function ConvertTo-DrillYamlString {
    param([string]$Value)
    # Backslashes must be escaped for YAML double-quoted scalars (Windows paths).
    $v = $Value -replace '[\r\n]+', ' '
    $v = $v -replace '\\', '\\\\'
    return ($v -replace '"', "'")
}

function Confirm-DrillAction {
    param([Parameter(Mandatory = $true)][string]$Description)
    if ((Get-DrillEnv 'DRILL_CONFIRM_DESTRUCTIVE') -eq 'CONFIRM-DRILL') {
        $script:DrillConfirmations.Add("env-authorized: $Description")
        return $true
    }
    if ([Environment]::UserInteractive) {
        $answer = Read-Host "CONFIRM: $Description -- type CONFIRM-DRILL"
        if ($answer -eq 'CONFIRM-DRILL') {
            $script:DrillConfirmations.Add("interactive: $Description")
            return $true
        }
    }
    throw "REFUSED: confirmation required for: $Description"
}

function Guard-DrillTarget {
    $p = Get-DrillEnv 'DRILL_TARGET_PROJECT'
    if ([string]::IsNullOrWhiteSpace($p)) {
        Stop-DrillRefused 'DRILL_TARGET_PROJECT must name a disposable Compose project'
    }
    $lower = $p.ToLowerInvariant()
    $protected = @('hotel-rag', 'hotel_rag', 'production', 'prod', 'live', 'staging', 'stage', 'main', 'default', 'docker-compose')
    if ($protected -contains $lower) { Stop-DrillRefused "protected target '$p' is never a drill target" }
    if ($lower -match 'prod|live') { Stop-DrillRefused "target '$p' looks non-disposable (prod/live); refused" }
    if ($lower -match '^hotel-(drill|capacity|chaos)([-_][a-z0-9_-]+)?$') {
        # allowed disposable shape
    } elseif ((Get-DrillEnv 'DRILL_ALLOW_NON_DISPOSABLE_TARGET') -eq '1') {
        Write-Warning "'$p' is outside the disposable allowlist; explicitly overridden by DRILL_ALLOW_NON_DISPOSABLE_TARGET=1"
    } else {
        Stop-DrillRefused "target '$p' is not a recognised disposable project; set DRILL_ALLOW_NON_DISPOSABLE_TARGET=1 only if you own the target"
    }
    $script:DrillProject = $p
    if (-not (Confirm-DrillAction "run a staged drill against project '$p'")) {
        Stop-DrillRefused "confirmation not given for target '$p'"
    }
}

function Invoke-DrillCompose {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)
    & docker compose -p $script:DrillProject @Arguments
}

function Invoke-DrillPsql {
    param([Parameter(Mandatory = $true)][string]$Database, [Parameter(Mandatory = $true)][string]$Sql)
    # POSTGRES_USER / POSTGRES_DB expand inside the container; no password or
    # connection string is present in the host process or the evidence file.
    if ($Database -eq 'DEFAULT') {
        & docker compose -p $script:DrillProject exec -T db sh -c 'psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"' drill-psql $Sql
    } else {
        & docker compose -p $script:DrillProject exec -T db sh -c 'psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$1" -c "$2"' drill-psql $Database $Sql
    }
}

# Read-only HTTP probe inside the disposable backend container: status, code,
# request_id and (optionally) readiness dependencies only -- no raw bodies.
$script:DrillProbeSnippet = @'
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
'@

function Invoke-DrillProbe {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [string]$Method = 'GET',
        [switch]$Dependencies
    )
    if ($Dependencies) {
        & docker compose -p $script:DrillProject exec -T backend python -c $script:DrillProbeSnippet $Path $Method deps
    } else {
        & docker compose -p $script:DrillProject exec -T backend python -c $script:DrillProbeSnippet $Path $Method
    }
}

function Wait-DrillDb {
    $timeout = [int](Get-DrillEnv 'DRILL_DB_WAIT_SECONDS' '90')
    $elapsed = 0
    while ($elapsed -lt $timeout) {
        & docker compose -p $script:DrillProject exec -T db sh -c 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB" -q' 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { return $true }
        Start-Sleep -Seconds 2
        $elapsed += 2
    }
    return $false
}

function Initialize-DrillEvidence {
    param(
        [Parameter(Mandatory = $true)][ValidateSet('resilience', 'capacity')][string]$Family,
        [Parameter(Mandatory = $true)][string]$Drill
    )
    $root = Join-Path $script:DrillRepoRoot "docs/$Family/evidence"
    New-Item -ItemType Directory -Force -Path $root | Out-Null
    $drillSafe = ($Drill -replace '[^A-Za-z0-9]', '_').ToLowerInvariant().Trim('_')
    if ([string]::IsNullOrWhiteSpace($drillSafe)) { Stop-DrillRefused "invalid drill name: $Drill" }
    $safe = ($script:DrillProject -replace '[^A-Za-z0-9]', '_').ToLowerInvariant().Trim('_')
    $file = Join-Path $root ("$(Get-DrillStamp)-$drillSafe-$safe.yaml")
    if (Test-Path $file) { Stop-DrillRefused "evidence file already exists: $file" }
    $script:DrillEvidenceFile = $file
    $lines = @(
        'schema_version: 1'
        'record_type: staged_drill_evidence'
        "drill: $Drill"
        ('recorded_at_utc: "{0}"' -f (Get-DrillStamp))
        ('operator: "{0}"' -f (ConvertTo-DrillYamlString (Get-DrillEnv 'DRILL_OPERATOR' 'unspecified-operator')))
        ('target_compose_project: "{0}"' -f (ConvertTo-DrillYamlString $script:DrillProject))
        'target_assessment: disposable-allowlist-or-explicit-override'
        'review_status: awaiting_human_review'
        'slo_status: PROPOSED_NOT_APPROVED'
        'credentials_logged: false'
        ('notes: "{0}"' -f (ConvertTo-DrillYamlString (Get-DrillEnv 'DRILL_NOTES')))
        'steps:'
    )
    [System.IO.File]::WriteAllText($file, (($lines -join "`n") + "`n"), (New-Object System.Text.UTF8Encoding($false)))
    return $file
}

function Add-DrillRecord {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string[]]$Command,
        [Parameter(Mandatory = $true)][scriptblock]$Action,
        [string]$Display
    )
    $lines = @("  - step: $Name", '    command: >-')
    if ($Display) { foreach ($c in ($Display -split "`n")) { $lines += '      ' + $c } }
    else { foreach ($c in $Command) { $lines += '      ' + $c } }
    $lines += '    output: |'
    $out = & $Action 2>&1
    $rc = $LASTEXITCODE
    if ($null -eq $out) {
        $lines += '      (no output)'
    } else {
        foreach ($l in [string[]]$out) { $lines += '      ' + $l }
    }
    $lines += "    exit_code: $rc"
    [System.IO.File]::AppendAllText($script:DrillEvidenceFile, (($lines -join "`n") + "`n"), (New-Object System.Text.UTF8Encoding($false)))
    return $rc
}

function Add-DrillObservation {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$Command,
        [Parameter(Mandatory = $true)][string]$Output
    )
    $lines = @("  - step: $Name", '    command: >-', ('      ' + $Command), '    output: |')
    foreach ($line in ($Output -split "`r?`n")) { $lines += '      ' + $line }
    [System.IO.File]::AppendAllText($script:DrillEvidenceFile, (($lines -join "`n") + "`n"), (New-Object System.Text.UTF8Encoding($false)))
}

function Add-DrillAssertion {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$Expected,
        [Parameter(Mandatory = $true)][string]$Observed
    )
    $result = if ($Expected -eq $Observed) { 'matched' } else { 'differ' }
    $lines = @("  - assertion: $Name")
    $pairs = @(
        [pscustomobject]@{ Key = 'expected'; Value = $Expected }
        [pscustomobject]@{ Key = 'observed'; Value = $Observed }
    )
    foreach ($pair in $pairs) {
        $key = [string]$pair.Key
        $value = [string]$pair.Value
        if ($value -match "`n") {
            $lines += "    $key`: |-"
            foreach ($line in ($value -split "`n")) { $lines += '      ' + $line }
        } else {
            $lines += ('    {0}: "{1}"' -f $key, (ConvertTo-DrillYamlString $value))
        }
    }
    $lines += "    result: $result"
    [System.IO.File]::AppendAllText($script:DrillEvidenceFile, (($lines -join "`n") + "`n"), (New-Object System.Text.UTF8Encoding($false)))
    return ($result -eq 'matched')
}

function New-DrillTmpDir {
    $script:DrillTmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("hotel-drill-" + (Get-DrillStamp) + "-" + [guid]::NewGuid().ToString('N').Substring(0, 6))
    New-Item -ItemType Directory -Path $script:DrillTmpDir | Out-Null
    return $script:DrillTmpDir
}

function Remove-DrillTmpDir {
    if ((Get-DrillEnv 'DRILL_KEEP_ARTIFACTS') -ne '1' -and $script:DrillTmpDir -and (Test-Path $script:DrillTmpDir)) {
        Remove-Item -Recurse -Force $script:DrillTmpDir
    }
}

function Complete-DrillEvidence {
    param(
        [Parameter(Mandatory = $true)][string]$Status,
        [Parameter(Mandatory = $true)][string]$Checks
    )
    $lines = @('confirmations:')
    if ($script:DrillConfirmations.Count -eq 0) {
        $lines += '  - none'
    } else {
        foreach ($c in $script:DrillConfirmations) { $lines += ('  - "' + (ConvertTo-DrillYamlString $c) + '"') }
    }
    $lines += "final_status: $Status"
    $lines += "verification_checks: $Checks"
    $lines += 'review_note: "Recorded observations only. No drill pass/fail or SLO approval is asserted; a human must review and commit this record."'
    [System.IO.File]::AppendAllText($script:DrillEvidenceFile, (($lines -join "`n") + "`n"), (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "Evidence written to: $($script:DrillEvidenceFile)"
}
