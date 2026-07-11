param(
    [string]$TaskName = "ChipStrategy_TPEX_DailyImport",
    [string]$RunAt = "15:30",
    [string]$CsvFolder = "C:\tpex_csv",
    [string]$ApiBase = "http://127.0.0.1:8000",
    [switch]$Recursive
)

$ErrorActionPreference = "Stop"

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$importScript = Join-Path $projectRoot "scripts\import_tpex_daily.ps1"

if (-not (Test-Path -LiteralPath $importScript)) {
    throw "Script not found: $importScript"
}

$argList = @(
    "-NoProfile",
    "-ExecutionPolicy", "Bypass",
    "-File", ('"{0}"' -f $importScript),
    "-ApiBase", ('"{0}"' -f $ApiBase),
    "-CsvFolder", ('"{0}"' -f $CsvFolder)
)
if ($Recursive) {
    $argList += "-Recursive"
}

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument ($argList -join " ")
$trigger = New-ScheduledTaskTrigger -Daily -At $RunAt
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description "Daily import TPEX broker CSV and warm screen APIs" `
    -Force | Out-Null

Write-Host "Task created: $TaskName"
Write-Host "Run time: daily $RunAt"
Write-Host "CSV folder: $CsvFolder"
Write-Host "Manual run: Start-ScheduledTask -TaskName `"$TaskName`""
