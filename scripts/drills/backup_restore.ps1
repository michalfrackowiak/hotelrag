# U2.2 staged drill: PostgreSQL pg_dump -> new database -> pg_restore -> checks.
# Windows / PowerShell variant. Same safety contract as backup_restore.sh:
# disposable target only, explicit confirmation before destructive steps,
# synthetic fixture only, no credentials in commands or evidence.
#
# Exit: this script throws on refusal/error and writes an evidence file with a
# 'final_status' and 'verification_checks'. A clean run is NOT a certification.
[CmdletBinding()]
param([switch]$Help)

if (-not $PSScriptRoot) { $PSScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path }
. (Join-Path $PSScriptRoot 'common.ps1')

if ($Help) {
    Write-Host 'Usage: $env:DRILL_TARGET_PROJECT="hotel-drill"; $env:DRILL_CONFIRM_DESTRUCTIVE="CONFIRM-DRILL"; .\scripts\drills\backup_restore.ps1'
    return
}
if (-not (Test-Path (Join-Path $script:DrillRepoRoot '.env'))) {
    Stop-DrillRefused 'expected .env at repository root; copy .env.example and set a non-placeholder DATABASE_PASSWORD'
}

Guard-DrillTarget
$project = $script:DrillProject
$stamp = Get-DrillStamp
$restoreDb = 'drill_restore_' + (($stamp -replace '[^A-Za-z0-9]', '').ToLowerInvariant())
$fixture = 'DRILL_FIXTURE_' + $stamp
$evidence = Initialize-DrillEvidence -Family resilience -Drill backup_restore
Write-Host "Evidence: $evidence"
Write-Host "Disposable project: $project ; temporary restore database: $restoreDb"

function Get-DrillScalar {
    param([string]$Sql, [string]$Database = 'DEFAULT')
    return ((Invoke-DrillPsql -Database $Database -Sql $Sql | Out-String).Trim())
}

function Save-DrillEvidence {
    param([string]$Status, [string]$Checks)
    Complete-DrillEvidence -Status $Status -Checks $Checks
}

try {
    Add-DrillRecord -Name 'build_backend_image' -Command @("docker compose -p $project build backend") -Action {
        Invoke-DrillCompose -Arguments @('build', 'backend')
    } | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'backend image build failed' }

    Add-DrillRecord -Name 'start_disposable_db' -Command @("docker compose -p $project up -d db") -Action {
        Invoke-DrillCompose -Arguments @('up', '-d', 'db')
    } | Out-Null
    if ($LASTEXITCODE -ne 0 -or -not (Wait-DrillDb)) { throw 'disposable DB did not become ready' }

    Add-DrillRecord -Name 'alembic_upgrade_head_source' -Command @("docker compose -p $project run --rm backend alembic upgrade head") -Action {
        Invoke-DrillCompose -Arguments @('run', '--rm', 'backend', 'alembic', 'upgrade', 'head')
    } | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'alembic upgrade head failed' }

    $revisionSql = 'SELECT version_num FROM alembic_version;'
    $countSql = 'SELECT COUNT(*) FROM hotel_bookings;'
    $revenueSql = 'SELECT ROUND(SUM(revenue), 2) FROM hotel_bookings;'
    $fixtureSql = "SELECT COUNT(*) FROM hotel_bookings WHERE hotel = '$fixture';"
    $indexSql = "SELECT indexname FROM pg_indexes WHERE tablename = 'hotel_bookings' AND indexname LIKE 'ix_hotel_bookings%' ORDER BY indexname;"

    $sourceRevision = Get-DrillScalar -Sql $revisionSql
    if (-not (Add-DrillAssertion -Name 'source_revision_is_head' -Expected '0004' -Observed $sourceRevision)) {
        throw "unexpected source revision: $sourceRevision"
    }

    $insertSql = "INSERT INTO hotel_bookings (hotel, is_canceled, lead_time, arrival_date_year, arrival_date_month, arrival_date_day_of_month, adr, stays_in_week_nights, stays_in_weekend_nights, country, revenue, market_segment, dataset_version, tenant_id, property_id) VALUES ('$fixture', 0, 10, 2026, 'January', 1, 100.00, 2, 1, 'ZZ', 300.00, 'drill', 'dev', 'default', 'default'), ('$fixture', 1, 20, 2026, 'February', 2, 150.00, 3, 1, 'ZZ', 600.00, 'drill', 'dev', 'default', 'default');"
    Add-DrillRecord -Name 'insert_synthetic_fixture' -Command @("psql INSERT INTO hotel_bookings (synthetic fixture, marker hotel='$fixture')") -Action {
        Invoke-DrillPsql -Database 'DEFAULT' -Sql $insertSql
    } | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'fixture insert failed' }

    $baseCount = Get-DrillScalar -Sql $countSql
    $baseRevenue = Get-DrillScalar -Sql $revenueSql
    $baseFixture = Get-DrillScalar -Sql $fixtureSql
    $baseIndexes = ((Invoke-DrillPsql -Database 'DEFAULT' -Sql $indexSql | Out-String).Trim())
    if ($baseFixture -ne '2') { throw 'fixture rows were not inserted' }

    $dumpFile = Join-Path (New-DrillTmpDir) ("hotel_$stamp.dump")
    $dumpDisplay = "docker compose -p $project exec -T db sh -c 'pg_dump ... -Fc' > <tmp>\hotel_$stamp.dump"
    Add-DrillRecord -Name 'pg_dump_custom_format' -Command @($dumpDisplay) -Display $dumpDisplay -Action {
        # cmd /c keeps the redirect binary-safe on Windows (see backup-and-restore.md).
        $line = "docker compose -p $project exec -T db sh -c `"pg_dump -U `$POSTGRES_USER -d `$POSTGRES_DB -Fc`" > `"$dumpFile`""
        & cmd.exe /c $line
    } | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'pg_dump failed' }

    Add-DrillRecord -Name 'dump_artifact_metadata' -Command @('stat + Get-FileHash (no credentials)') -Action {
        "size_bytes=$((Get-Item $dumpFile).Length)"
        "sha256=$((Get-FileHash -Algorithm SHA256 -Path $dumpFile).Hash.ToLowerInvariant())"
    } | Out-Null

    if (-not (Confirm-DrillAction "create database '$restoreDb' and run pg_restore --clean into it (disposable project '$project')")) {
        Stop-DrillRefused 'restore step not confirmed'
    }
    Add-DrillRecord -Name 'create_restore_database' -Command @("psql -c 'CREATE DATABASE $restoreDb;'") -Action {
        Invoke-DrillPsql -Database 'DEFAULT' -Sql "CREATE DATABASE $restoreDb;"
    } | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'CREATE DATABASE failed' }

    $restoreDisplay = "docker compose -p $project exec -T db sh -c 'pg_restore -U ... -d $restoreDb --clean --if-exists --no-owner' < <dump>"
    Add-DrillRecord -Name 'pg_restore_into_new_database' -Command @($restoreDisplay) -Display $restoreDisplay -Action {
        $line = "docker compose -p $project exec -T db sh -c `"pg_restore -U `$POSTGRES_USER -d $restoreDb --clean --if-exists --no-owner`" < `"$dumpFile`""
        & cmd.exe /c $line
    } | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'pg_restore failed' }

    $restoredRevision = Get-DrillScalar -Sql $revisionSql -Database $restoreDb
    $restoredCount = Get-DrillScalar -Sql $countSql -Database $restoreDb
    $restoredRevenue = Get-DrillScalar -Sql $revenueSql -Database $restoreDb
    $restoredFixture = Get-DrillScalar -Sql $fixtureSql -Database $restoreDb
    $restoredIndexes = ((Invoke-DrillPsql -Database $restoreDb -Sql $indexSql | Out-String).Trim())

    $mismatches = 0
    if (-not (Add-DrillAssertion -Name 'restored_revision_is_head' -Expected '0004' -Observed $restoredRevision)) { $mismatches++ }
    if (-not (Add-DrillAssertion -Name 'restored_row_count_matches_baseline' -Expected $baseCount -Observed $restoredCount)) { $mismatches++ }
    if (-not (Add-DrillAssertion -Name 'restored_revenue_matches_baseline' -Expected $baseRevenue -Observed $restoredRevenue)) { $mismatches++ }
    if (-not (Add-DrillAssertion -Name 'restored_fixture_rows_match_baseline' -Expected $baseFixture -Observed $restoredFixture)) { $mismatches++ }
    if (-not (Add-DrillAssertion -Name 'restored_index_set_matches_baseline' -Expected $baseIndexes -Observed $restoredIndexes)) { $mismatches++ }

    if ((Get-DrillEnv 'DRILL_KEEP_RESTORE_DB') -eq '1') {
        [System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  temporary_restore_database: kept by DRILL_KEEP_RESTORE_DB=1`n")
    } elseif (Confirm-DrillAction "drop temporary restore database '$restoreDb' (disposable cluster)") {
        Add-DrillRecord -Name 'drop_temporary_restore_database' -Command @("psql -c 'DROP DATABASE $restoreDb;'") -Action {
            Invoke-DrillPsql -Database 'DEFAULT' -Sql "DROP DATABASE $restoreDb;"
        } | Out-Null
        if ($LASTEXITCODE -ne 0) { $mismatches++ }
    }

    Remove-DrillTmpDir
    if ($env:DRILL_TEARDOWN -eq '1' -and (Confirm-DrillAction "delete disposable project '$project' and its named volumes")) {
        Add-DrillRecord -Name 'teardown_disposable_project' -Command @("docker compose -p $project down -v") -Action {
            Invoke-DrillCompose -Arguments @('down', '-v')
        } | Out-Null
    }

    if ($mismatches -eq 0) { Save-DrillEvidence -Status recorded -Checks all_assertions_matched }
    else {
        Save-DrillEvidence -Status recorded -Checks "${mismatches}_assertion(s)_differ"
        throw "$mismatches assertion(s) differed; see evidence"
    }
} catch {
    if (-not (Test-Path $script:DrillEvidenceFile)) { throw }
    $msg = (ConvertTo-DrillYamlString $_.Exception.Message)
    [System.IO.File]::AppendAllText($script:DrillEvidenceFile, "  runtime_error: `"$msg`"`n")
    if (-not (Select-String -Path $script:DrillEvidenceFile -Pattern '^final_status:' -Quiet)) {
        Complete-DrillEvidence -Status 'aborted' -Checks 'incomplete'
    }
    throw
}
