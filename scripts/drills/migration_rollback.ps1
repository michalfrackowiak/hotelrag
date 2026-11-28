# U2.2 staged drill: alembic upgrade head -> insert row -> downgrade -1 ->
# downgrade base -> upgrade head, with schema assertions (head = 0004).
# Windows / PowerShell variant; same safety contract as migration_rollback.sh.
[CmdletBinding()]
param([switch]$Help)

if (-not $PSScriptRoot) { $PSScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path }
. (Join-Path $PSScriptRoot 'common.ps1')

if ($Help) {
    Write-Host 'Usage: $env:DRILL_TARGET_PROJECT="hotel-drill"; $env:DRILL_CONFIRM_DESTRUCTIVE="CONFIRM-DRILL"; .\scripts\drills\migration_rollback.ps1'
    return
}
if (-not (Test-Path (Join-Path $script:DrillRepoRoot '.env'))) {
    Stop-DrillRefused 'expected .env at repository root; see .env.example'
}

Guard-DrillTarget
$project = $script:DrillProject
$stamp = Get-DrillStamp
$fixture = 'DRILL_ROLLBACK_' + $stamp
$evidence = Initialize-DrillEvidence -Family resilience -Drill migration_rollback
Write-Host "Evidence: $evidence"

function Get-DrillScalar {
    param([string]$Sql)
    return ((Invoke-DrillPsql -Database 'DEFAULT' -Sql $Sql | Out-String).Trim())
}
function Get-DrillMulti {
    param([string]$Sql)
    return (((Invoke-DrillPsql -Database 'DEFAULT' -Sql $Sql | Out-String).Trim()) -split "`r?`n" | Where-Object { $_ -ne '' })
}
function Invoke-AlembicStep {
    param([string]$Name, [string[]]$Arguments)
    Add-DrillRecord -Name $Name -Command @("docker compose -p $project run --rm backend alembic $($Arguments -join ' ')") -Action {
        Invoke-DrillCompose -Arguments (@('run', '--rm', 'backend', 'alembic') + $Arguments)
    } | Out-Null
    return $LASTEXITCODE
}

$script:mismatches = 0
function Assert-OrCount {
    param([string]$Name, [string]$Expected, [string]$Observed)
    if (-not (Add-DrillAssertion -Name $Name -Expected $Expected -Observed $Observed)) { $script:mismatches++ }
}

$revisionSql = 'SELECT version_num FROM alembic_version;'
$revisionCountSql = 'SELECT COUNT(*) FROM alembic_version;'
$countSql = 'SELECT COUNT(*) FROM hotel_bookings;'
$fixtureSql = "SELECT COUNT(*) FROM hotel_bookings WHERE hotel = '$fixture';"
$columnSql = "SELECT column_name FROM information_schema.columns WHERE table_name = 'hotel_bookings' AND column_name IN ('tenant_id','property_id','market_segment','dataset_version') ORDER BY column_name;"
$indexSql = "SELECT indexname FROM pg_indexes WHERE tablename = 'hotel_bookings' AND indexname LIKE 'ix_hotel_bookings%' ORDER BY indexname;"
$constraintSql = "SELECT conname FROM pg_constraint WHERE conrelid = 'hotel_bookings'::regclass AND contype = 'c' ORDER BY conname;"
$tableSql = "SELECT to_regclass('public.hotel_bookings');"

$headColumns = @('dataset_version', 'market_segment', 'property_id', 'tenant_id') -join "`n"
$headIndexes = @(
    'ix_hotel_bookings_arrival_date_month', 'ix_hotel_bookings_arrival_date_year',
    'ix_hotel_bookings_canceled_year', 'ix_hotel_bookings_country',
    'ix_hotel_bookings_country_year', 'ix_hotel_bookings_hotel',
    'ix_hotel_bookings_hotel_year_month', 'ix_hotel_bookings_tenant_property',
    'ix_hotel_bookings_year_month'
) -join "`n"
$pre0004Indexes = @(
    'ix_hotel_bookings_arrival_date_month', 'ix_hotel_bookings_arrival_date_year',
    'ix_hotel_bookings_canceled_year', 'ix_hotel_bookings_country',
    'ix_hotel_bookings_country_year', 'ix_hotel_bookings_hotel',
    'ix_hotel_bookings_hotel_year_month', 'ix_hotel_bookings_year_month'
) -join "`n"
$threeConstraints = @(
    'ck_hotel_bookings_adr_nonnegative', 'ck_hotel_bookings_is_canceled',
    'ck_hotel_bookings_stays_nonnegative'
) -join "`n"

try {
    Add-DrillRecord -Name 'build_backend_image' -Command @("docker compose -p $project build backend") -Action {
        Invoke-DrillCompose -Arguments @('build', 'backend')
    } | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'backend image build failed' }
    Add-DrillRecord -Name 'start_disposable_db' -Command @("docker compose -p $project up -d db") -Action {
        Invoke-DrillCompose -Arguments @('up', '-d', 'db')
    } | Out-Null
    if ($LASTEXITCODE -ne 0 -or -not (Wait-DrillDb)) { throw 'disposable DB did not become ready' }
    if ((Invoke-AlembicStep -Name 'upgrade_to_head' -Arguments @('upgrade', 'head')) -ne 0) { throw 'alembic upgrade head failed' }

    Assert-OrCount -Name 'head_revision' -Expected '0004' -Observed (Get-DrillScalar -Sql $revisionSql)
    Assert-OrCount -Name 'head_columns_0003_plus_0004' -Expected $headColumns -Observed ((Get-DrillMulti -Sql $columnSql) -join "`n")
    Assert-OrCount -Name 'head_index_count_nine' -Expected '9' -Observed ([string](Get-DrillMulti -Sql $indexSql).Count)
    Assert-OrCount -Name 'head_index_set' -Expected $headIndexes -Observed ((Get-DrillMulti -Sql $indexSql) -join "`n")
    Assert-OrCount -Name 'head_check_constraints' -Expected $threeConstraints -Observed ((Get-DrillMulti -Sql $constraintSql) -join "`n")

    $insertSql = "INSERT INTO hotel_bookings (hotel, is_canceled, lead_time, arrival_date_year, arrival_date_month, arrival_date_day_of_month, adr, stays_in_week_nights, stays_in_weekend_nights, country, revenue, market_segment, dataset_version, tenant_id, property_id) VALUES ('$fixture', 0, 10, 2026, 'January', 1, 120.00, 2, 1, 'ZZ', 360.00, 'drill', 'dev', 'default', 'default');"
    Add-DrillRecord -Name 'insert_fixture_row' -Command @("psql INSERT INTO hotel_bookings (synthetic marker hotel='$fixture')") -Action {
        Invoke-DrillPsql -Database 'DEFAULT' -Sql $insertSql
    } | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'fixture insert failed' }
    Assert-OrCount -Name 'fixture_row_present_at_head' -Expected '1' -Observed (Get-DrillScalar -Sql $fixtureSql)

    if (-not (Confirm-DrillAction "run 'alembic downgrade -1' in disposable project '$project' (drops 0004 columns/index)")) {
        Stop-DrillRefused 'downgrade -1 not confirmed'
    }
    if ((Invoke-AlembicStep -Name 'downgrade_minus_one_0004_to_0003' -Arguments @('downgrade', '-1')) -ne 0) { throw 'downgrade -1 failed' }
    Assert-OrCount -Name 'revision_after_downgrade_minus_one' -Expected '0003' -Observed (Get-DrillScalar -Sql $revisionSql)
    Assert-OrCount -Name 'columns_after_downgrade_minus_one' -Expected (@('dataset_version', 'market_segment') -join "`n") -Observed ((Get-DrillMulti -Sql $columnSql) -join "`n")
    Assert-OrCount -Name 'indexes_after_downgrade_minus_one' -Expected $pre0004Indexes -Observed ((Get-DrillMulti -Sql $indexSql) -join "`n")
    Assert-OrCount -Name 'fixture_row_survives_one_step_downgrade' -Expected '1' -Observed (Get-DrillScalar -Sql $fixtureSql)

    if (-not (Confirm-DrillAction "run 'alembic downgrade base' in disposable project '$project' (DROPS hotel_bookings and all rows)")) {
        Stop-DrillRefused 'downgrade base not confirmed'
    }
    if ((Invoke-AlembicStep -Name 'downgrade_base_to_pre_migration' -Arguments @('downgrade', 'base')) -ne 0) { throw 'downgrade base failed' }
    Assert-OrCount -Name 'no_revision_at_base' -Expected '0' -Observed (Get-DrillScalar -Sql $revisionCountSql)
    Assert-OrCount -Name 'table_absent_at_base' -Expected '' -Observed (Get-DrillScalar -Sql $tableSql)

    if ((Invoke-AlembicStep -Name 'upgrade_head_again' -Arguments @('upgrade', 'head')) -ne 0) { throw 're-upgrade failed' }
    Assert-OrCount -Name 'revision_after_reupgrade' -Expected '0004' -Observed (Get-DrillScalar -Sql $revisionSql)
    Assert-OrCount -Name 'columns_after_reupgrade' -Expected $headColumns -Observed ((Get-DrillMulti -Sql $columnSql) -join "`n")
    Assert-OrCount -Name 'indexes_after_reupgrade' -Expected $headIndexes -Observed ((Get-DrillMulti -Sql $indexSql) -join "`n")
    Assert-OrCount -Name 'constraints_after_reupgrade' -Expected $threeConstraints -Observed ((Get-DrillMulti -Sql $constraintSql) -join "`n")
    Assert-OrCount -Name 'table_empty_after_reupgrade' -Expected '0' -Observed (Get-DrillScalar -Sql $countSql)

    Add-DrillRecord -Name 'reinsert_fixture_after_reupgrade' -Command @("psql INSERT INTO hotel_bookings (synthetic marker hotel='$fixture')") -Action {
        Invoke-DrillPsql -Database 'DEFAULT' -Sql $insertSql
    } | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 're-insert failed' }
    Assert-OrCount -Name 'fixture_restored_after_reupgrade' -Expected '1' -Observed (Get-DrillScalar -Sql $fixtureSql)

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
