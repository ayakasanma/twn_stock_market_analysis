param(
    [string]$ApiBase = "http://127.0.0.1:8000",
    [string]$CsvFolder = "C:\tpex_csv",
    [switch]$Recursive,
    [string]$TradeDate = "",
    [int]$WarmMinVolume = 1000,
    [switch]$SkipWarmup
)

$ErrorActionPreference = "Stop"

function Invoke-Api([string]$Uri) {
    Write-Host ">> $Uri"
    return Invoke-RestMethod -Method Post -Uri $Uri -TimeoutSec 180
}

if (-not (Test-Path -LiteralPath $CsvFolder)) {
    New-Item -ItemType Directory -Path $CsvFolder -Force | Out-Null
    Write-Host "CSV folder not found, created: $CsvFolder"
    Write-Host "Please put TPEX CSV files into this folder, then run again."
    exit 0
}

$query = @()
$query += "folder=$([uri]::EscapeDataString($CsvFolder))"
$query += "volume_in_shares=true"
$query += "recursive=$($Recursive.IsPresent.ToString().ToLower())"
$effectiveTradeDate = $TradeDate
if ($effectiveTradeDate -eq "") {
    $effectiveTradeDate = (Get-Date -Format "yyyy-MM-dd")
    Write-Host "TradeDate not provided, default to today: $effectiveTradeDate"
}
$query += "trade_date=$([uri]::EscapeDataString($effectiveTradeDate))"
$importUri = "$ApiBase/api/data/import-tpex-broker-csv-folder?" + ($query -join "&")

Write-Host "=== [1/2] Import TPEX broker CSV ==="
$importResp = Invoke-Api $importUri
$loaded = $importResp.loaded_total
$fileCount = $importResp.file_count
Write-Host "Import done: loaded=$loaded, files=$fileCount"

if (-not $SkipWarmup) {
    Write-Host "=== [2/2] Warm up screen APIs ==="
    $warmUris = @(
        "$ApiBase/api/screen/rising?min_volume=$WarmMinVolume",
        "$ApiBase/api/screen/high-risk?lookback=5&rise_threshold=10&min_volume=$WarmMinVolume",
        "$ApiBase/api/screen/key-branch?lookback=10&min_total_net=300&min_concentration=0.25&limit=80"
    )
    foreach ($u in $warmUris) {
        Write-Host ">> GET $u"
        $resp = Invoke-RestMethod -Method Get -Uri $u -TimeoutSec 180
        if ($resp.count -ne $null) {
            Write-Host ("   count={0}" -f $resp.count)
        }
    }
}

Write-Host "=== Done ==="
Write-Host ("loaded_total={0}" -f $loaded)
