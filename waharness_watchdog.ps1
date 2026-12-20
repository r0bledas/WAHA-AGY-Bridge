$ErrorActionPreference = 'SilentlyContinue'

$baseDir = 'C:\waha'
$logFile = Join-Path $baseDir 'waharness_watchdog.log'
$pythonExe = 'C:\Program Files\Python311\python.exe'
$bridgeScript = Join-Path $baseDir 'agy_bridge.py'
$envFile = Join-Path $baseDir '.env'

function Write-WatchdogLog {
    param([string]$Message)
    try {
        if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 262144)) {
            $tail = Get-Content $logFile -Tail 200
            Set-Content -Path $logFile -Value $tail -Encoding UTF8
        }
        $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
        Add-Content -Path $logFile -Value "[$ts] $Message" -Encoding UTF8
    } catch {}
}

# Prevent overlapping runs
$createdNew = $false
$mutex = New-Object System.Threading.Mutex($true, 'Local\WaHarnessWatchdogMutex', [ref]$createdNew)
if (-not $createdNew) {
    exit 0
}

try {
    # 1. Read WAHA_API_KEY from .env
    $wahaApiKey = ''
    if (Test-Path $envFile) {
        $match = Select-String -Path $envFile -Pattern '^WAHA_API_KEY=(.+)$' | Select-Object -First 1
        if ($match) {
            $wahaApiKey = $match.Matches.Groups[1].Value.Trim().Trim('"').Trim("'")
        }
    }

    # 2. Ensure Docker Desktop, WAHA container, and 'default' session are healthy
    & docker info 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) {
        $ddProc = Get-Process -Name 'Docker Desktop' -ErrorAction SilentlyContinue
        $ddExe = 'C:\Program Files\Docker\Docker\Docker Desktop.exe'
        if (-not $ddProc -and (Test-Path $ddExe)) {
            Write-WatchdogLog 'Docker daemon unreachable and Docker Desktop not running; launching Docker Desktop...'
            Start-Process -FilePath $ddExe -ArgumentList '-Autostart'
        }
    } else {
        $dockerStatus = (& docker inspect -f '{{.State.Status}}' waha 2>$null)
        if ($LASTEXITCODE -eq 0 -and $dockerStatus) {
            $dockerStatus = $dockerStatus.Trim()
            if ($dockerStatus -ne 'running') {
                Write-WatchdogLog "WAHA container status is '$dockerStatus'; starting container..."
                & docker start waha 2>&1 | Out-Null
                Start-Sleep -Seconds 5
            }
        } else {
            Write-WatchdogLog 'WAHA container not found by inspect; attempting docker-compose up -d...'
            Push-Location $baseDir
            & docker-compose up -d 2>&1 | Out-Null
            Pop-Location
            Start-Sleep -Seconds 5
        }
    }

    if ($wahaApiKey) {
        try {
            $headers = @{ 'X-Api-Key' = $wahaApiKey }
            $sess = Invoke-RestMethod -Uri 'http://127.0.0.1:3001/api/sessions/default' -Headers $headers -TimeoutSec 5
            if ($sess -and ($sess.status -eq 'STOPPED' -or $sess.status -eq 'FAILED')) {
                Write-WatchdogLog "WAHA session 'default' status is '$($sess.status)'; starting session..."
                Invoke-RestMethod -Uri 'http://127.0.0.1:3001/api/sessions/default/start' -Method Post -Headers $headers -TimeoutSec 10 | Out-Null
            }
        } catch {
            # WAHA may still be booting right after Windows startup
        }
    }

    # 3. Check Bridge (5055) and WaHarness RPC (5056)
    function Test-BridgeHealth {
        try {
            $r55 = Invoke-WebRequest -Uri 'http://127.0.0.1:5055/' -TimeoutSec 5 -UseBasicParsing
            $r56 = Invoke-WebRequest -Uri 'http://127.0.0.1:5056/health' -TimeoutSec 3 -UseBasicParsing
            return ($r55.StatusCode -eq 200 -and $r56.StatusCode -eq 200)
        } catch {
            return $false
        }
    }

    if (Test-BridgeHealth) {
        exit 0
    }

    # Double-check after 3 seconds to avoid racing with an active restart
    Start-Sleep -Seconds 3
    if (Test-BridgeHealth) {
        exit 0
    }

    # Skip if an intentional /restart worker is currently running
    $restartWorker = Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -like '*restart_tunnel_worker.ps1*'
    }
    $restartMarker = Join-Path $baseDir '.restart_notify'
    $recentMarker = (Test-Path $restartMarker) -and (((Get-Date) - (Get-Item $restartMarker).LastWriteTime).TotalSeconds -lt 20)
    if ($restartWorker -or $recentMarker) {
        Write-WatchdogLog 'Skipping restart: tunnel restart worker is already in progress.'
        exit 0
    }

    Write-WatchdogLog 'WaHarness bridge health check failed (ports 5055/5056). Restarting agy_bridge.py...'

    # Stop any wedged bridge/supervisor processes
    $pids = Get-CimInstance Win32_Process | Where-Object {
        $_.Name -like 'python*' -and ($_.CommandLine -like '*agy_bridge.py*' -or $_.CommandLine -like '*supervisor.py*')
    } | Select-Object -ExpandProperty ProcessId
    foreach ($p in $pids) {
        try { Stop-Process -Id $p -Force -ErrorAction SilentlyContinue } catch {}
    }

    # Wait up to 5s for port 5055 to be released
    for ($w = 0; $w -lt 10; $w++) {
        $busy = Get-NetTCPConnection -LocalPort 5055 -State Listen -ErrorAction SilentlyContinue
        if (-not $busy) { break }
        Start-Sleep -Milliseconds 500
    }

    Start-Process -FilePath $pythonExe -ArgumentList "-u `"$bridgeScript`"" -WorkingDirectory $baseDir -WindowStyle Hidden

    # Wait up to 20s for both ports to come online
    $ok = $false
    for ($i = 0; $i -lt 10; $i++) {
        Start-Sleep -Seconds 2
        if (Test-BridgeHealth) {
            $ok = $true
            break
        }
    }

    if ($ok) {
        Write-WatchdogLog 'WaHarness bridge recovered and healthy on ports 5055 and 5056.'
    } else {
        Write-WatchdogLog 'WARNING: WaHarness bridge launched but did not pass health check within 20s.'
    }
} finally {
    try { $mutex.ReleaseMutex() } catch {}
    try { $mutex.Dispose() } catch {}
}
