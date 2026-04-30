param(
    [string]$TaskName = "ChipStrategy_Kline_CatchUp_Daily",
    [string]$RunAt = "14:35",
    [string]$ApiBase = "http://127.0.0.1:8000"
)

$ErrorActionPreference = "Stop"

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$updateScript = Join-Path $projectRoot "scripts\update_kline_daily.ps1"

if (-not (Test-Path -LiteralPath $updateScript)) {
    throw "Script not found: $updateScript"
}

$argList = @(
    "-NoProfile",
    "-ExecutionPolicy", "Bypass",
    "-File", ('"{0}"' -f $updateScript),
    "-ApiBase", ('"{0}"' -f $ApiBase)
)

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument ($argList -join " ")
$trigger = New-ScheduledTaskTrigger -Daily -At $RunAt
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description "Daily catch-up Kline from local API /api/data/catch-up-latest" `
    -Force | Out-Null

Write-Host "Task created: $TaskName"
Write-Host "Run time: daily $RunAt"
Write-Host "API base: $ApiBase"
Write-Host "Manual run: Start-ScheduledTask -TaskName `"$TaskName`""
