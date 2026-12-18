$ErrorActionPreference = 'Stop'

$root = 'C:\Users\Administrator\Downloads\lamar-trading-bot-main\lamar-trading-bot-main'
$python = Join-Path $root '.venv\Scripts\python.exe'
$ref = '283ba8c2164006196f3f19e6da9897fb7a272542'
$stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$backup = Join-Path $root ('dynamic-scalper-backup-' + $stamp)

Set-Location $root

if (!(Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Python environment not found: $python"
}

$confirmation = Read-Host 'Confirm the Gold Bot session is STOPPED and there are ZERO open LM-managed Gold positions. Type FLAT to continue'
if ($confirmation -cne 'FLAT') {
    throw 'Install cancelled. Do not restart the worker while LM-managed positions are open.'
}

$files = @(
    'managed_vps/worker.py',
    'managed_vps/strategy.py',
    'managed_vps/tests/test_profit_first_strategy.py',
    'tests/test_managed_vps_engine.py',
    'tests/test_managed_vps_loss_controls.py',
    'managed_vps/README.md'
)

# The new loss-control regression test may not exist in older ZIP checkouts.
$optionalNewFiles = @('tests/test_managed_vps_loss_controls.py')
$existingFiles = @()

foreach ($file in $files) {
    $destination = Join-Path $root $file
    if (Test-Path -LiteralPath $destination -PathType Leaf) {
        $existingFiles += $file
    }
    elseif ($file -notin $optionalNewFiles) {
        throw "Missing required project file: $destination"
    }
}

foreach ($file in $existingFiles) {
    $destination = Join-Path $root $file
    $backupFile = Join-Path $backup $file
    New-Item -ItemType Directory -Force -Path (Split-Path $backupFile) | Out-Null
    Copy-Item -LiteralPath $destination -Destination $backupFile -Force
}

try {
    foreach ($file in $files) {
        $destination = Join-Path $root $file
        $url = "https://raw.githubusercontent.com/plentyley5-blip/lamar-trading-bot/$ref/$file"
        Invoke-WebRequest -Uri $url -OutFile $destination -UseBasicParsing
        Write-Host "UPDATED: $file" -ForegroundColor Green
    }

    & $python -m py_compile managed_vps/worker.py
    if ($LASTEXITCODE -ne 0) { throw 'Python compilation failed.' }

    & $python -m unittest discover -s managed_vps/tests -p 'test_profit_first_strategy.py' -v
    if ($LASTEXITCODE -ne 0) { throw 'Dynamic scalper exit tests failed.' }

    & $python -m unittest discover -s tests -p 'test_managed_vps_basket_strategy.py' -v
    if ($LASTEXITCODE -ne 0) { throw 'Existing basket-entry regression tests failed.' }

    & $python -m unittest discover -s tests -p 'test_managed_vps_engine.py' -v
    if ($LASTEXITCODE -ne 0) { throw 'Managed VPS engine regression tests failed.' }

    & $python -m unittest discover -s tests -p 'test_managed_vps_loss_controls.py' -v
    if ($LASTEXITCODE -ne 0) { throw 'Managed VPS loss-control regression tests failed.' }

    & $python -m unittest discover -s tests -p 'test_mt5_managed_vps_settings.py' -v
    if ($LASTEXITCODE -ne 0) { throw 'MT5 settings API regression tests failed.' }

    Write-Host ''
    Write-Host 'DYNAMIC GOLD SCALPER UPDATE AND ALL LOCAL CHECKS PASSED.' -ForegroundColor Green
    Write-Host "Backup location: $backup" -ForegroundColor Cyan
    Write-Host 'The connector has NOT been restarted by this installer.'
    Write-Host 'Restart the existing managed-VPS connector only after these tests pass.'
    Write-Host 'Live-trading authorization, account credentials and spread-filter settings were not changed.'
}
catch {
    Write-Host ''
    Write-Host 'UPDATE OR TEST FAILED. RESTORING ORIGINAL FILES...' -ForegroundColor Red
    foreach ($file in $files) {
        $destination = Join-Path $root $file
        $backupFile = Join-Path $backup $file
        if (Test-Path -LiteralPath $backupFile -PathType Leaf) {
            Copy-Item -LiteralPath $backupFile -Destination $destination -Force
        }
        elseif ($file -notin $existingFiles -and (Test-Path -LiteralPath $destination -PathType Leaf)) {
            Remove-Item -LiteralPath $destination -Force
        }
    }
    throw
}
