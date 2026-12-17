$ErrorActionPreference = 'Stop'

$root = 'C:\Users\Administrator\Downloads\lamar-trading-bot-main\lamar-trading-bot-main'
$python = Join-Path $root '.venv\Scripts\python.exe'
$ref = 'c38e199029c2aed7a8842ca64136d8fb9ca2f33b'
$stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$backup = Join-Path $root ('basket-entry-backup-' + $stamp)

Set-Location $root

if (!(Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Python environment not found: $python"
}

$files = @(
    'managed_vps/worker.py',
    'tests/test_managed_vps_basket_strategy.py',
    'managed_vps/README.md'
)

foreach ($file in $files) {
    $destination = Join-Path $root $file
    if (!(Test-Path -LiteralPath $destination -PathType Leaf)) {
        throw "Missing project file: $destination"
    }
}

foreach ($file in $files) {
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

    & $python -m unittest discover -s tests -p 'test_managed_vps_basket_strategy.py' -v
    if ($LASTEXITCODE -ne 0) { throw 'Aggressive basket-entry tests failed.' }

    & $python -m unittest discover -s managed_vps/tests -p 'test_profit_first_strategy.py' -v
    if ($LASTEXITCODE -ne 0) { throw 'Legacy profit-management regression tests failed.' }

    & $python -m unittest discover -s tests -p 'test_managed_vps_engine.py' -v
    if ($LASTEXITCODE -ne 0) { throw 'Managed VPS engine regression tests failed.' }

    & $python -m unittest discover -s tests -p 'test_mt5_managed_vps_settings.py' -v
    if ($LASTEXITCODE -ne 0) { throw 'MT5 settings API tests failed.' }

    Write-Host ''
    Write-Host 'ALL AGGRESSIVE ENTRY UPDATE CHECKS PASSED.' -ForegroundColor Green
    Write-Host 'The running connector has NOT been restarted.'
    Write-Host "Backup location: $backup" -ForegroundColor Cyan
    Write-Host 'Spread limit and live-trading authorization were not changed.'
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
    }
    throw
}
