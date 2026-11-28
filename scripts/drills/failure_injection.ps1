# U2.2 staged drill: dependency faults in a DISPOSABLE Compose stack.
# Windows / PowerShell variant of failure_injection.sh. Same safety contract:
# disposable target only, confirmation before every fault and recovery step,
# probes print only status/code/request_id/dependencies, nothing is an SLO claim.
[CmdletBinding()]
param([switch]$Help)

if (-not $PSScriptRoot) { $PSScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path }
. (Join-Path $PSScriptRoot 'common.ps1')

if ($Help) {
    Write-Host 'Usage: $env:DRILL_TARGET_PROJECT="hotel-capacity"; $env:DRILL_RAG="0"; $env:DRILL_CONFIRM_DESTRUCTIVE="CONFIRM-DRILL"; .\scripts\drills\failure_injection.ps1'
    return
}
if (-not (Test-Path (Join-Path $script:DrillRepoRoot '.env'))) {
    Stop-DrillRefused 'expected .env at repository root; see .env.example'
}

Guard-DrillTarget
$project = $script:DrillProject
$rag = Get-DrillEnv 'DRILL_RAG' '0'
$evidence = Initialize-DrillEvidence -Family capacity -Drill failure_injection
Write-Host "Evidence: $evidence"

$script:mismatches = 0
function Assert-OrCount {
    param([string]$Name, [string]$Expected, [string]$Observed)
    if (-not (Add-DrillAssertion -Name $Name -Expected $Expected -Observed $Observed)) { $script:mismatches++ }
}
function Get-FirstToken { param([string]$Output) return ((($Output -split "`r?`n" | Where-Object { $_ -ne '' }) | Select-Object -First 1) -split '\s+')[0] }
function Test-HasText { param([string]$Output, [string]$Needle) if ($Output -match [regex]::Escape($Needle)) { return 'present' } else { return 'missing' } }
function Probe-AndRecord {
    param([string]$Name, [string]$Path, [string]$Method = 'GET', [switch]$Dependencies)
    $out = (Invoke-DrillProbe -Path $Path -Method $Method -Dependencies:$Dependencies 2>&1 | Out-String).Trim()
    $label = "probe $Method /api/v1$Path in disposable backend (deps=$($Dependencies.IsPresent))"
    Add-DrillObservation -Name $Name -Command $label -Output $out | Out-Null
    return $out
}
function Wait-DrillLive {
    $timeout = [int](Get-DrillEnv 'DRILL_BACKEND_WAIT_SECONDS' '120')
    $elapsed = 0
    while ($elapsed -lt $timeout) {
        $out = (Invoke-DrillProbe -Path '/health/live' -Method 'GET' 2>$null | Out-String).Trim()
        if ((Get-FirstToken -Output $out) -eq '200') { return $true }
        Start-Sleep -Seconds 3
        $elapsed += 3
    }
    return $false
}

try {
    $upArgs = @('up', '-d', '--build', 'db', 'backend')
    if ($rag -eq '1') { $upArgs = @('--profile', 'ollama', 'up', '-d', '--build', 'db', 'backend', 'ollama') }
    Add-DrillRecord -Name 'start_disposable_stack' -Command @("docker compose -p $project $($upArgs -join ' ')") -Action {
        Invoke-DrillCompose -Arguments $upArgs
    } | Out-Null
    if ($LASTEXITCODE -ne 0 -or -not (Wait-DrillDb)) { throw 'disposable stack did not become ready' }
    if (-not (Wait-DrillLive)) { throw 'backend liveness never became 200' }

    $ragMode = ((Invoke-DrillCompose -Arguments @('exec', '-T', 'backend', 'sh', '-c', 'printf "%s\n" "${RAG_ENABLED:-unset}"') | Out-String).Trim())
    [System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  rag_profile_requested: `"$rag`"`n  rag_enabled_in_container: `"$ragMode`"`n")

    $baseLive = Probe-AndRecord -Name 'baseline_liveness' -Path '/health/live'
    $baseReady = Probe-AndRecord -Name 'baseline_readiness' -Path '/health/ready' -Dependencies
    Probe-AndRecord -Name 'baseline_analytics' -Path '/analytics' -Method 'POST' | Out-Null
    Assert-OrCount -Name 'baseline_liveness_200' -Expected '200' -Observed (Get-FirstToken $baseLive)
    # Analytics-only mode (DRILL_RAG != 1) has no ready RAG chain by design, so
    # readiness is 503 with healthy dependencies; RAG mode expects 200.
    $expectedReady = if ($rag -eq '1') { '200' } else { '503' }
    Assert-OrCount -Name 'baseline_readiness_expected' -Expected $expectedReady -Observed (Get-FirstToken $baseReady)
    Assert-OrCount -Name 'baseline_database_dependency_available' -Expected 'absent' -Observed (Test-HasText $baseReady 'not available')

    if (-not (Confirm-DrillAction "stop the db service in disposable project '$project' (database outage exercise)")) {
        Stop-DrillRefused 'DB outage not confirmed'
    }
    Add-DrillRecord -Name 'stop_db_fault' -Command @("docker compose -p $project stop db") -Action {
        Invoke-DrillCompose -Arguments @('stop', 'db')
    } | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'stop db failed' }
    Start-Sleep -Seconds 3
    $outageLive = Probe-AndRecord -Name 'db_outage_liveness' -Path '/health/live'
    $outageReady = Probe-AndRecord -Name 'db_outage_readiness' -Path '/health/ready' -Dependencies
    $outageAnalytics = Probe-AndRecord -Name 'db_outage_analytics' -Path '/analytics' -Method 'POST'
    Assert-OrCount -Name 'db_outage_liveness_still_200' -Expected '200' -Observed (Get-FirstToken $outageLive)
    Assert-OrCount -Name 'db_outage_readiness_is_503' -Expected '503' -Observed (Get-FirstToken $outageReady)
    Assert-OrCount -Name 'db_outage_database_dependency_degraded' -Expected 'present' -Observed (Test-HasText $outageReady 'not available')
    $analyticsStatus = Get-FirstToken $outageAnalytics
    if ($analyticsStatus -match '^[45][0-9][0-9]$') {
        Assert-OrCount -Name 'db_outage_analytics_has_request_id' -Expected 'present' -Observed (Test-HasText $outageAnalytics 'request_id=')
    } else {
        Assert-OrCount -Name 'db_outage_analytics_is_an_error' -Expected '4xx/5xx' -Observed $analyticsStatus
    }

    if (-not (Confirm-DrillAction "restart the db service in disposable project '$project' (DB recovery)")) {
        Stop-DrillRefused 'DB recovery not confirmed'
    }
    Add-DrillRecord -Name 'recover_db' -Command @("docker compose -p $project start db") -Action {
        Invoke-DrillCompose -Arguments @('start', 'db')
    } | Out-Null
    if ($LASTEXITCODE -ne 0 -or -not (Wait-DrillDb)) { throw 'DB recovery failed' }
    $recReady = Probe-AndRecord -Name 'db_recovery_readiness' -Path '/health/ready' -Dependencies
    $recAnalytics = Probe-AndRecord -Name 'db_recovery_analytics' -Path '/analytics' -Method 'POST'
    Assert-OrCount -Name 'db_recovery_readiness_expected' -Expected $expectedReady -Observed (Get-FirstToken $recReady)
    Assert-OrCount -Name 'db_recovery_database_dependency_available' -Expected 'absent' -Observed (Test-HasText $recReady 'not available')
    Assert-OrCount -Name 'db_recovery_analytics_200' -Expected '200' -Observed (Get-FirstToken $recAnalytics)

    if ($rag -ne '1') {
        [System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  - step: ollama_and_index_faults`n    result: not_run`n    reason: `"DRILL_RAG is not 1; ollama profile disabled (see FAILURE_INJECTION.md)`"`n")
    } else {
        if (-not (Confirm-DrillAction "stop ollama in disposable project '$project' (model outage exercise)")) {
            Stop-DrillRefused 'Ollama outage not confirmed'
        }
        Add-DrillRecord -Name 'stop_ollama_fault' -Command @("docker compose -p $project --profile ollama stop ollama") -Action {
            Invoke-DrillCompose -Arguments @('--profile', 'ollama', 'stop', 'ollama')
        } | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'stop ollama failed' }
        Start-Sleep -Seconds 2
        Probe-AndRecord -Name 'ollama_outage_readiness' -Path '/health/ready' -Dependencies | Out-Null
        Probe-AndRecord -Name 'ollama_outage_ask' -Path '/ask' -Method 'POST' | Out-Null
        $analyticsDuringOllama = Probe-AndRecord -Name 'ollama_outage_analytics' -Path '/analytics' -Method 'POST'
        Assert-OrCount -Name 'ollama_outage_analytics_still_200' -Expected '200' -Observed (Get-FirstToken $analyticsDuringOllama)
        [System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  ollama_outage_expected: `"readiness reports vector_store/qa_chain not initialized and /ask is unavailable; compare with the observed fields above`"`n")

        if (-not (Confirm-DrillAction "start ollama and recreate backend in disposable project '$project' (model recovery)")) {
            Stop-DrillRefused 'Ollama recovery not confirmed'
        }
        Add-DrillRecord -Name 'recover_ollama' -Command @("docker compose -p $project --profile ollama start ollama") -Action {
            Invoke-DrillCompose -Arguments @('--profile', 'ollama', 'start', 'ollama')
        } | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'start ollama failed' }
        Add-DrillRecord -Name 'recreate_backend_after_ollama' -Command @("docker compose -p $project up -d --force-recreate backend") -Action {
            Invoke-DrillCompose -Arguments @('up', '-d', '--force-recreate', 'backend')
        } | Out-Null
        if (-not (Wait-DrillLive)) { throw 'backend liveness not restored after Ollama recovery' }
        $recOllamaReady = Probe-AndRecord -Name 'ollama_recovery_readiness' -Path '/health/ready' -Dependencies
        Assert-OrCount -Name 'ollama_recovery_readiness_200' -Expected '200' -Observed (Get-FirstToken $recOllamaReady)

        $corruptCmd = 'mkdir -p "${FAISS_INDEX_DIR:-faiss_index}" && [ -f "${FAISS_INDEX_DIR:-faiss_index}/index.faiss" ] && cp "${FAISS_INDEX_DIR:-faiss_index}/index.faiss" "${FAISS_INDEX_DIR:-faiss_index}/index.faiss.drill-backup" || true; printf "CORRUPT-DRILL" > "${FAISS_INDEX_DIR:-faiss_index}/index.faiss"'
        if (-not (Confirm-DrillAction "write invalid bytes into a COPY of the FAISS index in disposable project '$project' (original moved aside)")) {
            Stop-DrillRefused 'index corruption not confirmed'
        }
        Add-DrillRecord -Name 'corrupt_index_copy' -Command @("docker compose -p $project exec -T backend sh -c '<write invalid bytes to index.faiss; original kept as .drill-backup>'") -Action {
            Invoke-DrillCompose -Arguments @('exec', '-T', 'backend', 'sh', '-c', $corruptCmd)
        } | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'index corruption step failed' }
        Add-DrillRecord -Name 'recreate_backend_with_rebuild_mode' -Command @("docker compose -p $project up -d --force-recreate -e RAG_INDEX_RECOVERY_MODE=rebuild backend") -Action {
            Invoke-DrillCompose -Arguments @('up', '-d', '--force-recreate', '-e', 'RAG_INDEX_RECOVERY_MODE=rebuild', 'backend')
        } | Out-Null
        if (-not (Wait-DrillLive)) { throw 'backend liveness not restored after index rebuild' }
        $idxReady = Probe-AndRecord -Name 'corrupt_index_rebuild_readiness' -Path '/health/ready' -Dependencies
        Assert-OrCount -Name 'corrupt_index_rebuild_readiness_200' -Expected '200' -Observed (Get-FirstToken $idxReady)
        [System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  corrupt_index_expected: `"with RAG_INDEX_RECOVERY_MODE=rebuild the index is rebuilt from DB data; in fail mode readiness 503 is expected (not an incident)`"`n")
    }

    if ((Get-DrillEnv 'DRILL_TEARDOWN') -eq '1' -and (Confirm-DrillAction "delete disposable project '$project' and its named volumes")) {
        Add-DrillRecord -Name 'teardown_disposable_project' -Command @("docker compose -p $project down -v") -Action {
            Invoke-DrillCompose -Arguments @('down', '-v')
        } | Out-Null
    }

    if ($script:mismatches -eq 0) { Complete-DrillEvidence -Status recorded -Checks all_assertions_matched }
    else {
        Complete-DrillEvidence -Status recorded -Checks "$($script:mismatches)_assertion(s)_differ"
        throw "$($script:mismatches) assertion(s) differed; see evidence"
    }
} catch {
    $msg = ConvertTo-DrillYamlString $_.Exception.Message
    [System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  runtime_error: `"$msg`"`n")
    if (-not (Select-String -Path $script:DrillEvidenceFile -Pattern '^final_status:' -Quiet)) {
        Complete-DrillEvidence -Status 'aborted' -Checks 'incomplete'
    }
    throw
}
