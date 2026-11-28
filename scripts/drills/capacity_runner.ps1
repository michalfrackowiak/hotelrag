# U2.2 capacity/load scenario runner SKELETON (PowerShell variant).
# Never generates samples: with no DRILL_SAMPLES_FILE it writes an explicit
# not_run record with null results; with real raw rows it computes p50/p95/p99,
# error rates and the observation window from those rows only.
[CmdletBinding()]
param([switch]$Help)

if (-not $PSScriptRoot) { $PSScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path }
. (Join-Path $PSScriptRoot 'common.ps1')

if ($Help) {
    Write-Host 'Raw CSV header: timestamp_utc,latency_ms,status[,endpoint] (timestamp_utc optional).'
    Write-Host 'Usage: $env:DRILL_TARGET_PROJECT="hotel-capacity"; .\scripts\drills\capacity_runner.ps1'
    Write-Host 'With data: $env:DRILL_SAMPLES_FILE="C:\path\raw.csv"; $env:DRILL_SCENARIO="S2"; .\scripts\drills\capacity_runner.ps1'
    return
}

Guard-DrillTarget
$samples = Get-DrillEnv 'DRILL_SAMPLES_FILE'
$scenario = Get-DrillEnv 'DRILL_SCENARIO' 'skeleton'
$format = (Get-DrillEnv 'DRILL_SAMPLES_FORMAT' 'csv').ToLowerInvariant()
$evidence = Initialize-DrillEvidence -Family capacity -Drill "capacity-$scenario"
Write-Host "Evidence: $evidence"

function Write-DrillContext {
    $pairs = [ordered]@{
        scenario            = $scenario
        dataset_tier        = Get-DrillEnv 'DRILL_DATASET_TIER' 'not_recorded'
        concurrency_tier    = Get-DrillEnv 'DRILL_CONCURRENCY_TIER' 'not_recorded'
        compose_profile     = Get-DrillEnv 'DRILL_PROFILE' 'not_recorded'
        load_tool_version   = Get-DrillEnv 'DRILL_TOOL_VERSION' 'not_recorded'
        config_snapshot_ref = Get-DrillEnv 'DRILL_CONFIG_SNAPSHOT' 'not_recorded'
        slo_status          = 'PROPOSED_NOT_APPROVED'
    }
    $lines = foreach ($key in $pairs.Keys) {
        '{0}: "{1}"' -f $key, (ConvertTo-DrillYamlString ([string]$pairs[$key]))
    }
    [System.IO.File]::AppendAllText($script:DrillEvidenceFile, (($lines -join "`n") + "`n"), (New-Object System.Text.UTF8Encoding($false)))
}

if ([string]::IsNullOrWhiteSpace($samples)) {
    [System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  - step: raw_samples`n    result: not_run`n    reason: `"no DRILL_SAMPLES_FILE supplied; no values fabricated`"`n")
    [System.IO.File]::AppendAllText($script:DrillEvidenceFile, "sample_count: 0`nobservation_window:`n  start: null`n  end: null`n  source: none`npercentiles_ms:`n  method: nearest_rank_on_sorted_raw_samples`n  p50: null`n  p95: null`n  p99: null`nerror_rates:`n  status_5xx: null`n  status_429: null`n  all_non_2xx: null`n")
    Write-DrillContext
    Complete-DrillEvidence -Status not_run -Checks no_measurements
    return
}

if (-not (Test-Path -Path $samples -PathType Leaf)) {
    [System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  - step: raw_samples`n    result: aborted`n    reason: `"DRILL_SAMPLES_FILE is unreadable or empty`"`n")
    Write-DrillContext
    Complete-DrillEvidence -Status aborted -Checks invalid_sample_file
    throw "DRILL_SAMPLES_FILE is not a readable file: $samples"
}

$latencies = New-Object 'System.Collections.Generic.List[double]'
$statuses = New-Object 'System.Collections.Generic.List[int]'
$timestamps = New-Object 'System.Collections.Generic.List[string]'

if ($format -eq 'jsonl') {
    foreach ($line in (Get-Content -Path $samples)) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        $row = $line | ConvertFrom-Json
        $latValue = [string]$row.latency_ms
        $stValue = [string]$row.status
        $lat = 0.0; $st = 0
        if (-not [double]::TryParse($latValue, [ref]$lat) -or -not [int]::TryParse($stValue, [ref]$st)) {
            [System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  - step: raw_samples`n    result: aborted`n    reason: `"sample row has non-numeric latency/status`"`n")
            Write-DrillContext
            Complete-DrillEvidence -Status aborted -Checks invalid_sample_rows
            throw 'sample row has non-numeric latency/status'
        }
        $latencies.Add($lat); $statuses.Add($st)
        if ($row.timestamp_utc) { $timestamps.Add([string]$row.timestamp_utc) }
    }
} else {
    $rows = @(Import-Csv -Path $samples)
    if ($rows.Count -eq 0 -or -not ($rows[0].PSObject.Properties.Name -contains 'latency_ms') -or -not ($rows[0].PSObject.Properties.Name -contains 'status')) {
        [System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  - step: raw_samples`n    result: aborted`n    reason: `"CSV must have latency_ms and status columns and at least one row`"`n")
        Write-DrillContext
        Complete-DrillEvidence -Status aborted -Checks invalid_sample_rows
        throw 'CSV must have latency_ms and status columns and at least one row'
    }
    foreach ($row in $rows) {
        $lat = 0.0; $st = 0
        if (-not [double]::TryParse([string]$row.latency_ms, [ref]$lat) -or -not [int]::TryParse([string]$row.status, [ref]$st)) {
            [System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  - step: raw_samples`n    result: aborted`n    reason: `"sample row has non-numeric latency/status`"`n")
            Write-DrillContext
            Complete-DrillEvidence -Status aborted -Checks invalid_sample_rows
            throw 'sample row has non-numeric latency/status'
        }
        $latencies.Add($lat); $statuses.Add($st)
        if ($row.timestamp_utc) { $timestamps.Add([string]$row.timestamp_utc) }
    }
}

$total = $statuses.Count
if ($total -eq 0) {
    [System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  - step: raw_samples`n    result: aborted`n    reason: `"no valid sample rows`"`n")
    Write-DrillContext
    Complete-DrillEvidence -Status aborted -Checks invalid_sample_rows
    throw 'no valid sample rows'
}

$sorted = @($latencies | Sort-Object)
function Get-DrillPercentile {
    param([double]$Quantile, [int]$Count, [object[]]$SortedValues)
    $index = [int][math]::Floor($Quantile * $Count)
    if ($index -lt 1) { $index = 1 }
    if ($index -gt $Count) { $index = $Count }
    return ([double]$SortedValues[$index - 1]).ToString('F3', [System.Globalization.CultureInfo]::InvariantCulture)
}
function Get-DrillRate {
    param([int]$Count, [int]$Total)
    if ($Total -eq 0) { return 'null' }
    return ([double]$Count / $Total).ToString('F6', [System.Globalization.CultureInfo]::InvariantCulture)
}

$p50 = Get-DrillPercentile -Quantile 0.50 -Count $total -SortedValues $sorted
$p95 = Get-DrillPercentile -Quantile 0.95 -Count $total -SortedValues $sorted
$p99 = Get-DrillPercentile -Quantile 0.99 -Count $total -SortedValues $sorted
$c5xx = @($statuses | Where-Object { $_ -ge 500 -and $_ -lt 600 }).Count
$c429 = @($statuses | Where-Object { $_ -eq 429 }).Count
$cNon2xx = @($statuses | Where-Object { $_ -lt 200 -or $_ -ge 300 }).Count

if ($timestamps.Count -gt 0) {
    $ordered = @($timestamps | Sort-Object)
    $tsMin = $ordered[0]
    $tsMax = $ordered[$ordered.Count - 1]
    $windowSource = 'derived_from_raw_sample_timestamps'
} else {
    $tsMin = Get-DrillEnv 'DRILL_WINDOW_START' 'null'
    $tsMax = Get-DrillEnv 'DRILL_WINDOW_END' 'null'
    $windowSource = 'operator_provided_or_missing'
}

[System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  - step: raw_samples`n    result: computed_from_external_samples`n    source_file: `"$(ConvertTo-DrillYamlString $samples)`"`n    rows: $total`n")
[System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  - step: interpretation`n    note: `"Numbers above are observations from the supplied raw rows only. PROPOSED thresholds are not approved and no SLO is met or missed.`"`n")
[System.IO.File]::AppendAllText($script:DrillEvidenceFile, "sample_count: $total`nobservation_window:`n  start: `"$(ConvertTo-DrillYamlString $tsMin)`"`n  end: `"$(ConvertTo-DrillYamlString $tsMax)`"`n  source: `"$windowSource`"`n")
[System.IO.File]::AppendAllText($script:DrillEvidenceFile, "percentiles_ms:`n  method: nearest_rank_on_sorted_raw_samples`n  p50: $p50`n  p95: $p95`n  p99: $p99`n")
[System.IO.File]::AppendAllText($script:DrillEvidenceFile, "error_rates:`n  status_5xx: $(Get-DrillRate -Count $c5xx -Total $total)`n  status_429: $(Get-DrillRate -Count $c429 -Total $total)`n  all_non_2xx: $(Get-DrillRate -Count $cNon2xx -Total $total)`n")
[System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  counts:`n    status_5xx: $c5xx`n    status_429: $c429`n    all_non_2xx: $cNon2xx`n")
Write-DrillContext
Complete-DrillEvidence -Status recorded -Checks computed_from_raw_samples_no_approval
