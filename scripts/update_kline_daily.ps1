param(
    [string]$ApiBase = "http://127.0.0.1:8000",
    [int]$TimeoutSec = 1800,
    [int]$MaxRetry = 2
)

$ErrorActionPreference = "Stop"

$url = "$ApiBase/api/data/catch-up-latest"
$attempt = 0
$ok = $false

while (-not $ok -and $attempt -le $MaxRetry) {
    $attempt += 1
    try {
        Write-Host "[$(Get-Date -Format s)] catch-up attempt $attempt -> $url"
        $r = Invoke-RestMethod -Method Post -Uri $url -TimeoutSec $TimeoutSec
        $status = [string]$r.status
        Write-Host "status=$status"
        if ($status -eq "already_latest") {
            Write-Host "latest_in_db=$($r.latest_in_db)"
        } elseif ($status -eq "catched_up") {
            Write-Host "latest_before=$($r.latest_before) latest_target=$($r.latest_target) touched=$($r.stocks_touched) failed=$($r.stocks_failed)"
        } else {
            Write-Host "message=$($r.message)"
        }
        # 暖快取：讓儀表板與兩大篩選頁在使用時已是新資料
        $warmUrls = @(
            "$ApiBase/api/screen/rising?min_volume=1000",
            "$ApiBase/api/screen/high-risk?lookback=5&rise_threshold=10&min_volume=1000",
            "$ApiBase/api/dashboard"
        )
        foreach ($wu in $warmUrls) {
            try {
                $wr = Invoke-RestMethod -Method Get -Uri $wu -TimeoutSec 180
                if ($wr.as_of) {
                    Write-Host "warm ok: $wu as_of=$($wr.as_of)"
                } else {
                    Write-Host "warm ok: $wu"
                }
            } catch {
                Write-Warning "warm fail: $wu => $($_.Exception.Message)"
            }
        }
        $ok = $true
    } catch {
        Write-Warning "Attempt $attempt failed: $($_.Exception.Message)"
        if ($attempt -le $MaxRetry) {
            Start-Sleep -Seconds (5 * $attempt)
        } else {
            throw
        }
    }
}
